"""Rehearse the pinned state-29 to v2.2.0 reference RPM upgrade (DL-389, DL-601)."""

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from check import check, digest, read, require

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PINS = {
    "old": ("61f30a80ed2bb3f07ab5eefdc0fdbd5e27ae45ef", "2.1.0", 29),
    "new": ("857badb2ffa7b6dd36004a851af2562bc6998190", "2.2.0", 30),
}
SUMS = "eca10197ba5229af896c0e6d29bd825c3e8f957dea997d6c7fab7fd4e8988cb2"
LABEL = "dsl41.rpm-drill"


def release(path):
    sums = path / "SHA256SUMS"
    require(digest(sums) == SUMS, "unexpected v2.2.0 checksums")
    for line in sums.read_text().splitlines():
        expected, name = line.split()
        require(digest(path / name) == expected, f"wrong asset: {name}")


def source(path, version, state):
    actual = tomllib.loads((path / "pyproject.toml").read_text())["project"]["version"]
    ledger = (path / "src/dsl41/runner_ledger.py").read_text().splitlines()
    require(
        actual == version and f"STATE_MACHINE_VERSION = {state}" in ledger,
        f"expected {version} writing state {state}",
    )


def owned(info, cid, token):
    return info["Id"] == cid and (info["Config"].get("Labels") or {}).get(LABEL) == token


class Drill:
    def __init__(self, out):
        self.out = out.resolve()
        require(not self.out.is_relative_to(ROOT), "keep evidence outside the checkout")
        self.out.mkdir(mode=0o700)
        self.log = self.out / "commands.log"
        self.token = secrets.token_hex(16)

    def run(self, *args, cwd=ROOT, capture=False, timeout=180, stdin=None, stdout=None):
        cmd = list(map(str, args))
        with self.log.open("ab", buffering=0) as log:
            log.write(f"\n$ {shlex.join(cmd)}\n".encode())
            start = time.monotonic()
            result = subprocess.run(
                cmd,
                cwd=cwd,
                timeout=timeout,
                stdin=stdin or subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else stdout or log,
                stderr=log,
            )
            if capture and args[:2] != ("podman", "inspect"):
                log.write(result.stdout)
            log.write(f"\nexit {result.returncode} in {time.monotonic() - start:.2f}s\n".encode())
            result.check_returncode()
            return result.stdout.decode().strip() if capture else None

    def acquire(self):
        self.run(
            "git", "diff", "--exit-code", PINS["old"][0], PINS["new"][0], "--", "scripts/offline"
        )
        for side, (commit, version, state) in PINS.items():
            path = self.out / side
            path.mkdir()
            with (self.out / f"{side}.tar").open("w+b") as stream:
                self.run("git", "archive", commit, stdout=stream)
                stream.seek(0)
                with tarfile.open(fileobj=stream) as archive:
                    archive.extractall(path, filter="data")
            source(path, version, state)
        old = self.out / "old"
        new = self.out / "new"
        self.run(
            "gh", "release", "download", "v2.2.0", "--repo", "mrbald/dsl41", "--dir", new / "inputs"
        )
        release(new / "inputs")
        self.run("uv", "build", "--wheel", cwd=old)
        (wheel,) = (old / "dist").glob("*.whl")
        self.run("bash", "scripts/export-release-inputs.sh", wheel, "inputs", cwd=old)
        shutil.copy2(wheel, old / "inputs")
        for path in (old, new):
            (wheel,) = (path / "inputs").glob("*.whl")
            self.run(
                sys.executable,
                "-I",
                path / "scripts/offline/bundle.py",
                "verify-inputs",
                path,
                wheel,
                path / "inputs",
            )
        shutil.copy2(new / "examples/nightbank/deploy/dsl41-engine.service", self.out)

    def inspect(self, cid):
        (info,) = json.loads(
            self.run("podman", "inspect", "--type", "container", cid, capture=True)
        )
        require(owned(info, cid, self.token), "refusing foreign container")
        return info

    @contextmanager
    def container(self, phase):
        args = ["--pull=never", "--label", f"{LABEL}={self.token}", "--cpus=2", "--memory=3g"]
        if phase != "fetch":
            args.append("--network=none")
        if phase == "service":
            args.append("--systemd=always")
        cmd = ["/sbin/init"] if phase == "service" else ["sleep", "1800"]
        cid = self.run("podman", "create", *args, self.image, *cmd, capture=True)
        require(re.fullmatch("[a-f0-9]{64}", cid), "missing container ID")
        try:
            info = self.inspect(cid)
            require(info["Image"] == self.image and not info["Mounts"], "unexpected image or mount")
            if phase != "fetch":
                require(info["HostConfig"]["NetworkMode"] == "none", "network enabled")
            self.run("podman", "start", cid)
            if phase != "fetch":
                self.run("podman", "exec", cid, "bash", "-ec", 'test "$(ls /sys/class/net)" = lo')
            self.run("podman", "exec", cid, "mkdir", "/drill")
            yield cid
        except BaseException:
            # Keep the failed filesystem and the first error even if stopping fails (DL-587).
            print(f"{phase} failed. Inspect {cid} with {LABEL}={self.token}", file=sys.stderr)
            try:
                self.inspect(cid)
                self.run("podman", "stop", "--time", "30", cid, timeout=60)
            except Exception as stop_error:
                print(f"Could not confirm stop: {stop_error}", file=sys.stderr)
            raise
        else:
            self.inspect(cid)
            self.run("podman", "rm", "--force", cid, timeout=60)

    def stage(self, phase, files, result):
        print(f"{phase} ...", flush=True)
        with self.container(phase) as cid:
            with (self.out / "transfer.tar").open("w+b") as stream:
                with tarfile.open(fileobj=stream, mode="w") as archive:
                    for name in files:
                        archive.add(self.out / name, arcname=name)
                stream.seek(0)
                self.run(
                    "podman", "exec", "-i", cid, "tar", "-C", "/drill", "-xf", "-", stdin=stream
                )
            script = "service.sh" if phase == "service" else "build.sh"
            self.run("podman", "exec", "-w", "/drill", cid, "bash", script, phase, timeout=1200)
            for name in result:
                self.run("podman", "cp", f"{cid}:/drill/{name}", self.out / name)
            if phase == "service":
                verify(self.out)

    def execute(self, image, lifecycle):
        host = self.run(
            "podman",
            "info",
            "--format",
            "{{.Host.Hostname}} {{.Host.Arch}} {{.Host.Security.Rootless}}",
            capture=True,
        )
        self.run("podman", "system", "connection", "list", "--format", "{{.Name}} {{.Default}}")
        self.image, arch = self.run(
            "podman",
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Architecture}}",
            image,
            capture=True,
        ).split()
        require(
            host.split()[-2:] == [arch, "true"] and arch in ("amd64", "arm64"),
            "need a native rootless Podman target",
        )
        require(re.fullmatch("[a-f0-9]{64}", self.image), "need a local image ID")
        (self.out / "inputs.json").write_text(
            json.dumps(
                dict(
                    pins=PINS,
                    image=self.image,
                    host=host,
                    connection=os.getenv("CONTAINER_CONNECTION", "default"),
                    host_override_sha256=hashlib.sha256(os.environb[b"CONTAINER_HOST"]).hexdigest()
                    if "CONTAINER_HOST" in os.environ
                    else None,
                    lifecycle=lifecycle,
                ),
                indent=2,
            )
        )
        self.run("git", "rev-parse", "HEAD")
        self.run("uv", "--version")
        self.run("podman", "--version")
        self.run("gh", "--version")
        self.run(sys.executable, "--version")
        self.acquire()
        for name in ("build.sh", "service.sh", "check.py", "run.py"):
            shutil.copy2(HERE / name, self.out)
        common = ["build.sh", "old/scripts/offline", "new/scripts/offline"]
        inputs = [
            f"{side}/{name}" for side in PINS for name in ("pyproject.toml", "uv.lock", "inputs")
        ]
        bundles = ["old/bundle", "new/bundle"]
        self.stage("fetch", common + inputs, bundles)
        self.stage("build", common + bundles, ["packages"])
        if lifecycle:
            shutil.copy2(HERE.parent / "rpm-lifecycle.sh", self.out)
            self.stage("lifecycle", common + ["new/bundle", "rpm-lifecycle.sh"], [])
        self.stage(
            "service", ["packages", "service.sh", "check.py", "dsl41-engine.service"], ["evidence"]
        )
        (self.out / "completed.json").write_text(json.dumps(inventory(self.out), indent=2))


def inventory(out):
    names = [
        "commands.log",
        "inputs.json",
        "build.sh",
        "service.sh",
        "check.py",
        "run.py",
        "dsl41-engine.service",
        "packages/SHA256SUMS",
    ]
    if read(out / "inputs.json")["lifecycle"]:
        names.append("rpm-lifecycle.sh")
    for group in ("packages", "evidence", "old/inputs", "new/inputs"):
        for path in (out / group).iterdir():
            if path.is_file() and not path.name.endswith(("-wal", "-shm")):
                names.append(str(path.relative_to(out)))
    return {name: digest(out / name) for name in sorted(names)}


def packages(out, machine):
    expected = {f"dsl41-offline-{v}-1.el8.{machine}.rpm" for _, v, _ in PINS.values()}
    for line in (out / "SHA256SUMS").read_text().splitlines():
        sha, name = line.split()
        require(name in expected, "unexpected RPM name")
        expected.remove(name)
        require(digest(out / name) == sha, "RPM changed")
    require(not expected, "missing RPM checksum")


def verify(out):
    release(out / "new/inputs")
    machine = {"arm64": "aarch64", "amd64": "x86_64"}[read(out / "inputs.json")["host"].split()[-2]]
    packages(out / "packages", machine)
    for side, (commit, version, state) in PINS.items():
        source(out / side, version, state)
        require(read(out / "inputs.json")["pins"][side] == [commit, version, state], "wrong source")
        manifest = out / "packages" / f"{side}.json"
        require(
            digest(manifest) == digest(out / "evidence" / f"{side}-manifest.json"),
            "manifest changed",
        )
        data = read(manifest)
        require(data["target"]["machine"] == machine, "wrong architecture")
        require(data["release_wheel"] == f"dsl41-{version}-py3-none-any.whl", "wrong wheel")
        for name in ("pyproject.toml", "uv.lock"):
            require(
                digest(out / side / name) == data["files"][name]["sha256"],
                "source metadata changed",
            )
        wheel = data["release_wheel"]
        require(
            data["wheels"][wheel]["sha256"] == digest(out / side / "inputs" / wheel),
            "wheel changed",
        )
    check(out / "evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="new private output, or existing evidence for --check"
    )
    parser.add_argument("--check", action="store_true", help="read saved evidence without Podman")
    parser.add_argument("--image", help="trusted local Rocky 8 image name or ID")
    parser.add_argument(
        "--lifecycle",
        action="store_true",
        help="also exercise failed post and erase in another container",
    )
    args = parser.parse_args()
    if args.check:
        if args.image or args.lifecycle:
            parser.error("--check takes only a directory")
        require(
            read(args.directory / "completed.json") == inventory(args.directory),
            "saved files differ from the completed run",
        )
        verify(args.directory)
    else:
        if not args.image or args.image.startswith("-"):
            parser.error("supply --image for a fresh run")
        os.environ.pop("VIRTUAL_ENV", None)
        os.environ["PYTHON"] = sys.executable
        drill = Drill(args.directory)
        print("Evidence:", drill.out, flush=True)
        drill.execute(args.image, args.lifecycle)


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
    ) as error:
        sys.exit(f"RPM drill failed: {error}")
