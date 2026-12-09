"""Run the guarded offline conversion from v29 to v30."""

from __future__ import annotations

import argparse
import fcntl
from hashlib import sha256
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dsl41.canon import canonical_bytes
from dsl41.main_config import load_host
from dsl41.reload_plan import RereadRefused
from dsl41.runner_clock import EngineError
from dsl41.runner_control import ControlClientError
from dsl41.runner_journal import decode_snapshot

from . import storage as store
from .storage import Json

PACKAGE = Path(__file__).parent
V29 = ("29", store.SOURCE_LAYOUT)
V30 = (str(store.TARGET_STATE), store.TARGET_LAYOUT)
MIGR8_PIN = "94896e441efeb0057177e554729b537098b7478cb8e60e6f52addcb2967f4056"

# Run under the selected interpreter. Editable packages and inherited import paths are excluded.
_IDENTIFY = """
from hashlib import sha256
from importlib import import_module, metadata
from pathlib import Path
import json, sys
name = sys.argv[1]
package = Path(import_module(name).__file__).resolve().parent
prefix = Path(sys.prefix).resolve()
if sys.prefix == sys.base_prefix or not package.is_relative_to(prefix):
    raise SystemExit(f'{name} must be installed in its own virtual environment')
h = sha256()
for file in sorted(package.rglob('*')):
    if file.is_file() and '__pycache__' not in file.parts and file.suffix not in ('.pyc', '.pyo'):
        if file.is_symlink():
            raise SystemExit(f'linked package file {file}')
        h.update(file.relative_to(package).as_posix().encode() + b'\\0' + sha256(file.read_bytes()).digest())
result = {'digest': h.hexdigest(), 'prefix': str(prefix), 'package': str(package),
          'version': metadata.version(name)}
if name == 'dsl41':
    from dsl41.runner_ledger import STATE_MACHINE_VERSION
    from dsl41.runner_archive import ARCHIVE_LAYOUT
    result['format'] = [str(STATE_MACHINE_VERSION), ARCHIVE_LAYOUT]
print(json.dumps(result))
"""


def _child(argv: list[str], fences: tuple[int, ...] = ()) -> str:
    result = subprocess.run(argv, text=True, capture_output=True, pass_fds=fences, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        )
    return result.stdout


def identify(python: Path, package: str = "dsl41") -> Json:
    return store.json_object(_child([str(python), "-I", "-B", "-c", _IDENTIFY, package]))


def _absolute(value: object, field: str) -> Path:
    if not isinstance(value, str):
        raise ValueError(f"{field} requires an absolute path")
    path = Path(value)
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError(f"{field} must use a canonical absolute parent")
    return path


def _names(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        raise ValueError(f"{field} must be an array of job names")
    if len(set(value)) != len(value):
        raise ValueError(f"{field} repeats a job name")
    return tuple(value)


@dataclass(frozen=True)
class Site:
    config: Path
    root: Path
    state: Path
    old: Path
    new: Path
    migr8: Path
    old_digest: str
    new_digest: str
    hold_jobs: tuple[str, ...]
    force_watchers: tuple[str, ...]

    @classmethod
    def read(cls, path: Path) -> Site:
        settings = tomllib.loads(path.read_text())
        paths = ("config", "state_dir", "v29_python", "migr8_python")
        required = {*paths, "v29_digest", "v30_digest"}
        optional = {"hold_jobs", "force_watchers"}
        if not required <= settings.keys() or settings.keys() - required - optional:
            raise ValueError(
                f"{path}: expected {sorted(required)} with optional {sorted(optional)}"
            )
        cfg, state, old, migr8 = (_absolute(settings[name], name) for name in paths)
        root = Path(load_host(cfg).run_root)
        if root.resolve() != root or state.resolve() != state:
            raise ValueError("run root and state directory must be canonical")
        if state.is_relative_to(root) or root.is_relative_to(state) or cfg.is_relative_to(root):
            raise ValueError("keep the state directory and main config outside the run root")
        holds = _names(settings.get("hold_jobs", []), "hold_jobs")
        force = _names(settings.get("force_watchers", []), "force_watchers")
        if not set(force) <= set(holds):
            raise ValueError("force_watchers must be in hold_jobs")
        return cls(
            cfg,
            root,
            state,
            old,
            Path(sys.executable),
            migr8,
            settings["v29_digest"],
            settings["v30_digest"],
            holds,
            force,
        )

    def path(self, name: str) -> Path:
        return self.state / name

    def create_state(self, *, managed: bool = True) -> None:
        self.state.mkdir(mode=0o700, exist_ok=True)
        mode = self.state.lstat()
        if (
            not stat.S_ISDIR(mode.st_mode)
            or mode.st_uid != os.geteuid()
            or stat.S_IMODE(mode.st_mode) != 0o700
        ):
            raise ValueError(
                f"{self.state}: expected a private directory owned by the service user"
            )
        if managed:
            for name in ("service.lock", "actions.lock"):
                fd = os.open(self.path(name), os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
                os.close(fd)
        store.sync_dir(self.state)
        store.sync_dir(self.state.parent)

    def binding(self) -> Json:
        return {
            "root": str(self.root),
            "state_dir": str(self.state),
            "config": str(self.config),
            "config_digest": store.digest(self.config),
            "old": str(self.old),
            "new": str(self.new),
            "migr8": str(self.migr8),
            "v29_digest": self.old_digest,
            "v30_digest": self.new_digest,
            "hold_jobs": list(self.hold_jobs),
            "force_watchers": list(self.force_watchers),
        }

    def service_binding(self, target: bool) -> Json:
        return {
            "root": str(self.root),
            "state_dir": str(self.state),
            "config": str(self.config),
            "python": str(self.new if target else self.old),
            "digest": self.new_digest if target else self.old_digest,
        }

    def runtime(self, target: bool) -> Json:
        python, expected, fmt = (
            (self.new, self.new_digest, V30) if target else (self.old, self.old_digest, V29)
        )
        actual = identify(python)
        store.require(
            actual["digest"] == expected and tuple(actual["format"]) == fmt,
            f"{python}: installed runtime does not match the pinned digest and formats {fmt}",
        )
        return actual

    def worker(self, action: str, *args: str, fences: tuple[int, ...] = ()) -> Json:
        return store.json_object(
            _child(
                [
                    str(self.old),
                    "-I",
                    "-B",
                    str(PACKAGE / "storage.py"),
                    action,
                    str(self.root),
                    *args,
                ],
                fences,
            )
        )


def _restore_sibling(root: Path) -> Path:
    key = sha256(os.fsencode(root)).hexdigest()[:16]
    return root.with_name(f".dsl41-restore-{key}")


def _mountpoint(path: Path) -> bool:
    if path.is_mount():
        return True
    if sys.platform != "linux":
        return False
    name = os.fsencode(path)
    for char, escaped in (
        (b"\\", b"\\134"),
        (b" ", b"\\040"),
        (b"\t", b"\\011"),
        (b"\n", b"\\012"),
    ):
        name = name.replace(char, escaped)
    with open("/proc/self/mountinfo", "rb") as mounts:
        return any(line.split()[4] == name for line in mounts)


def _rollback_topology(site: Site, *, restoring: bool = False) -> Path:
    parent = site.root.parent
    shelf = _restore_sibling(site.root)
    store.require(
        not site.state.is_relative_to(shelf),
        "state directory overlaps the reserved restore sibling",
    )
    directory = parent.stat()
    mode = os.W_OK | os.X_OK
    store.require(
        os.access(parent, mode, effective_ids=os.access in os.supports_effective_ids)
        and not os.statvfs(parent).f_flag & os.ST_RDONLY,
        f"{parent}: service user needs a writable, searchable parent for rollback renames",
    )
    if not restoring or site.root.exists():
        current = site.root.lstat()
        store.require(
            stat.S_ISDIR(current.st_mode)
            and current.st_dev == directory.st_dev
            and not _mountpoint(site.root),
            f"{site.root}: run root must be a directory rather than a mountpoint",
        )
        store.require(
            not directory.st_mode & stat.S_ISVTX
            or os.geteuid() in (0, directory.st_uid, current.st_uid),
            f"{parent}: the sticky directory does not allow the service user to rename the run root",
        )
    if os.path.lexists(shelf):
        store.require(restoring, f"{shelf}: reserved restore sibling already exists")
        found = shelf.lstat()
        store.require(
            stat.S_ISDIR(found.st_mode)
            and found.st_dev == directory.st_dev
            and found.st_uid == os.geteuid()
            and stat.S_IMODE(found.st_mode) == 0o700
            and not _mountpoint(shelf),
            f"{shelf}: unsafe restore sibling",
        )
    return shelf


def check(site: Site) -> Json:
    _rollback_topology(site)
    site.runtime(False)
    return site.worker("check")


def inhibit(site: Site) -> Json:
    site.create_state()
    with store.lock(site.path("service.lock")):
        site.path("permit.json").unlink(missing_ok=True)
        store.sync_dir(site.state)
    return {"inhibited": True}


def _units(site: Site, identity: Json, backup: Path, *, pending: str | None) -> store.Inventory:
    units = site.path("migrations")
    units.mkdir(exist_ok=True)
    raw, source_digest = store.prepare_snapshot(backup, identity)
    prepared = canonical_bytes(raw)
    decoded = decode_snapshot(identity["snapshot_seq"], prepared, where="v30 migration input")
    store.require(
        decoded.rows.schedule_floor is None and decoded.rows.schedule_seq == 0,
        "converted snapshot contains activated scheduling state",
    )
    for database in ("archive", "engine"):
        directory = units / database
        shutil.copytree(
            PACKAGE / "manifests" / database,
            directory,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        ctx = {key: identity[key] for key in ("root_id", "first_source_seq", "last_source_seq")}
        ctx["source_digest"] = source_digest
        if pending is not None and database == "engine":
            ctx["pending_state"] = pending
        store.persist(directory / "unit/cutover.json", ctx)
        if database == "engine":
            snapshot = directory / "unit/snapshot.json"
            with snapshot.open("wb") as output:
                output.write(prepared)
                output.flush()
                os.fsync(output.fileno())
            store.sync_dir(snapshot.parent)
        cfg = units / f"{database}.toml"
        with cfg.open("w") as output:
            output.write(
                '[database]\nadapter = "sqlite"\n'
                f"path = {json.dumps(str(site.root / (database + '.db')))}\n"
                '[lock]\nprovider = "file"\ntimeout_seconds = 10\n'
                '[sqlite]\njournal_mode = "wal"\nsynchronous = "full"\n'
                "busy_timeout_ms = 5000\n"
            )
            output.flush()
            os.fsync(output.fileno())
    store.sync_dir(units)
    return store.manifest(units)


def _migr8(site: Site, database: str, verb: str, fences: tuple[int, ...]) -> Json:
    units = site.path("migrations")
    report: Json = json.loads(
        _child(
            [
                str(site.migr8),
                "-I",
                "-B",
                "-m",
                "migr8.cli",
                verb,
                "--json",
                "--config",
                str(units / f"{database}.toml"),
                "--manifest",
                str(units / database / "manifest.toml"),
            ],
            fences,
        )
    )
    store.persist(site.path(f"{database}-{verb}.json"), report)
    if verb != "migrate":
        store.require(
            report["success_count"] == 1 and report["pending_count"] == 0,
            f"migr8 did not verify the {database} migration",
        )
    return report


def _sealed_inputs(
    site: Site, artifacts: Json, fences: tuple[int, ...], *, pending: str | None
) -> Json:
    offline = pending is not None
    seal, backup = site.path("source.json"), site.path("backup")
    if seal.exists():
        known = store.json_file(seal)
        store.require(
            known.get("pending_state") == pending
            and known["site"] == site.binding()
            and known["artifacts"] == artifacts,
            "site bindings or installed artifacts changed since the source seal",
        )
        store.require(known["backup"] == store.manifest(backup), "sealed backup changed")
        if pending is not None:
            store.require(
                pending == store.PENDING_STATE_PREFIX + store.inventory_digest(known["backup"]),
                "backup inventory does not match the pending upgrade",
            )
        store.require(
            known["units"] == store.manifest(site.path("migrations")), "migration units changed"
        )
        return known
    identity = site.worker("check-native" if offline else "check", fences=fences)
    if not offline:
        from .watch import check_holds

        check_holds(site, identity)
    original = store.manifest(site.root, exclude_offline=offline)
    if pending is not None:
        store.require(
            pending == store.PENDING_STATE_PREFIX + store.inventory_digest(original),
            "source inventory changed before sealing the offline upgrade",
        )
    store.clone_root(site.root, backup, original, exclude_offline=offline)
    store.require(
        store.manifest(backup) == original == store.manifest(site.root, exclude_offline=offline),
        "whole-root backup or source differs; retain the copy for diagnosis",
    )
    known = {
        "site": site.binding(),
        "artifacts": artifacts,
        "identity": identity,
        "backup": original,
        "units": _units(site, identity, backup, pending=pending),
        "holds": store.digest(site.path("holds.json")) if site.hold_jobs else None,
    }
    if pending is not None:
        known["pending_state"] = pending
    store.persist(seal, known)
    return known


def _unchanged_live(site: Site, known: Json, state: str, *, pending: str | None) -> None:
    before = dict(known["backup"])
    after = store.manifest(site.root, exclude_offline=pending is not None)
    # The archive is allowed to gain verified batches. Only SQLite sidecars can change
    # before the live transaction; the logical live store is checked below.
    remove = {
        name + suffix
        for name in ("archive.db", "engine.db")
        for suffix in ("", "-wal", "-shm", "-journal", ".m8lock")
    }
    store.require(
        {k: v for k, v in after.items() if k not in remove}
        == {k: v for k, v in before.items() if k not in remove},
        "non-database run-root evidence changed",
    )
    with store.inspect(site.root / "engine.db") as live:
        meta = store.meta(live)
        identity = known["identity"]
        store.require(
            all(meta[key] == identity[key] for key in ("root_id", "baseline_id")),
            "live root identity changed",
        )
        snapshot = live.execute(
            "SELECT state_version FROM snapshots WHERE seq = ?", (identity["snapshot_seq"],)
        ).fetchone()
        if state == "29" or (state == pending and snapshot == (29,)):
            with store.inspect(site.path("backup/engine.db")) as sealed:
                for table in (
                    "journal",
                    "snapshots",
                    "configs",
                    "meta",
                    "transitions",
                    "job_runs",
                    "job_records",
                    "transitions_coverage",
                    "history_coverage",
                    "transitions_history",
                    "transitions_pruned",
                    "sqlite_sequence",
                ):
                    sql = f"SELECT * FROM {table}"
                    if table == "meta" and state == pending:
                        sql += " WHERE key <> 'state_version'"
                    held = sealed.execute(sql)
                    current = live.execute(sql)
                    store.require(
                        all(a == b for a, b in zip(held, current, strict=True)),
                        f"source table {table} changed since sealing",
                    )


def convert(site: Site) -> Json:
    with (
        store.lock(site.path("service.lock")) as service_fd,
        store.lock(site.root / "leader.lock") as leader_fd,
        store.lock(site.root / "archive.db.lock") as archive_fd,
    ):
        store.require(
            not site.path("permit.json").exists(), "inhibit the service before conversion"
        )
        store.require(
            not site.path("restore.json").exists(), "this conversion has entered rollback"
        )
        store.require(
            not site.path("released.json").exists(), "this conversion has released workload"
        )
        _rollback_topology(site)
        pair = store.check_pair(site.root)
        store.require(
            pair in (V29, ("29", store.TARGET_LAYOUT), V30), f"invalid database pair {pair}"
        )
        return _convert(site, pair, archive_fd, (service_fd, leader_fd, archive_fd))


def _convert(
    site: Site,
    pair: tuple[str, str],
    archive_fd: int,
    fences: tuple[int, ...],
    *,
    pending: str | None = None,
) -> Json:
    artifacts = {
        "v29": site.runtime(False),
        "v30": site.runtime(True),
        "migr8": identify(site.migr8, "migr8"),
    }
    store.require(
        artifacts["v29"]["prefix"] != artifacts["v30"]["prefix"], "use two installed runtimes"
    )
    store.require(
        artifacts["migr8"]["digest"] == MIGR8_PIN,
        "migr8 package differs from qualified 33c5d4e",
    )
    if pending is not None:
        site.create_state(managed=False)
    known = _sealed_inputs(site, artifacts, fences, pending=pending)
    identity = known["identity"]
    _unchanged_live(site, known, pair[0], pending=pending)
    live = site.root / "engine.db"
    if pending is not None and pair == V29:
        store.publish_state(live, V29[0], pending)
    handoff_path = site.path("archive-handoff.json")
    seal = store.digest(site.path("source.json"))
    backup = site.path("backup")
    if handoff_path.exists():
        handoff = store.json_file(handoff_path)
        store.require(handoff["source"] == seal, "archive handoff names another source")
    else:
        store.require(pair[1] == store.SOURCE_LAYOUT, "a converted archive has no source handoff")
        copied = site.worker("catch-up", str(backup), str(archive_fd), fences=fences)
        lineage = store.archive_lineage(site.root, backup, identity)
        with store.inspect(site.root / "archive.db") as archive:
            archive_digest = store.archive_data_digest(archive)
        handoff = {
            "source": seal,
            "digest": archive_digest,
            "copied": copied,
            "lineage": lineage,
        }
        store.persist(handoff_path, handoff)
    store.verify_handoff(site.root, identity, handoff["digest"])
    _migr8(site, "archive", "migrate", fences)
    _migr8(site, "archive", "status", fences)
    store.require(
        store.check_pair(site.root)[1] == store.TARGET_LAYOUT,
        "archive conversion did not commit",
    )
    store.verify_handoff(site.root, identity, handoff["digest"])
    _migr8(site, "engine", "migrate", fences)
    for database in ("archive", "engine"):
        _migr8(site, database, "validate", fences)
    verified = store.verified_conversion(
        site.root, backup, identity, handoff["digest"], pending=pending
    )
    store.require(store.manifest(backup) == known["backup"], "whole-root backup changed")
    result = {"source": seal, "handoff": store.digest(handoff_path), "verification": verified}
    store.persist(site.path("verified.json"), result)
    if pending is not None:
        store.publish_state(live, pending, V30[0])
    return result


def _verified(site: Site) -> Json:
    result = store.json_file(site.path("verified.json"))
    store.require(
        result["source"] == store.digest(site.path("source.json"))
        and result["handoff"] == store.digest(site.path("archive-handoff.json")),
        "verification names another source or archive handoff",
    )
    source = store.json_file(site.path("source.json"))
    store.require(source["site"] == site.binding(), "site bindings changed after verification")
    return source


def _check_pair(site: Site, target: bool, identity: Json) -> None:
    want = V30 if target else V29
    with (
        store.inspect(site.root / "engine.db") as live,
        store.inspect(site.root / "archive.db") as archive,
    ):
        meta = store.meta(live)
        store.require(
            (meta["state_version"], store.meta(archive)["layout"]) == want,
            f"refusing incompatible live/archive pair; expected {want}",
        )
        store.require(
            all(meta[key] == identity[key] for key in ("root_id", "baseline_id")),
            "launcher saw a different live root",
        )
        if target:
            cutover = archive.execute(
                "SELECT source_state, target_state, last_source_seq FROM archive_cutovers"
                " WHERE root_id = ?",
                (identity["root_id"],),
            ).fetchone()
            store.require(
                cutover == ("29", "30", identity["last_source_seq"]),
                "archive cutover binding changed",
            )


def _service_identity(identity: Json) -> Json:
    return {key: identity[key] for key in ("root_id", "baseline_id", "last_source_seq")}


def _service_record(site: Site, target: bool) -> tuple[Path, Json]:
    path = site.path("admitted.json" if target else "restored.json")
    saved = store.json_file(path)
    store.require(
        saved["site"] == site.service_binding(target), "installed service binding changed"
    )
    return path, saved


def admit(site: Site) -> Json:
    with store.lock(site.path("service.lock")):
        target = not site.path("restore.json").exists()
        runtime = site.runtime(target)
        record_path = site.path("admitted.json" if target else "restored.json")
        with store.lock(site.root / "leader.lock"), store.lock(site.root / "archive.db.lock"):
            if target and not record_path.exists():
                _rollback_topology(site)
                source = _verified(site)
                identity = source["identity"]
                _check_pair(site, True, identity)
                handoff = store.json_file(site.path("archive-handoff.json"))
                store.require(
                    store.manifest(site.path("backup")) == source["backup"], "sealed backup changed"
                )
                store.verified_conversion(
                    site.root, site.path("backup"), identity, handoff["digest"]
                )
                admitted: Json = {
                    "site": site.service_binding(True),
                    "identity": _service_identity(identity),
                    "verification": store.digest(site.path("verified.json")),
                }
                store.persist(record_path, admitted)
            record_path, record = _service_record(site, target)
            identity = record["identity"]
            _check_pair(site, target, identity)
            permit = {
                "target": target,
                "basis": store.digest(record_path),
                "runtime": runtime,
                "root": identity["root_id"],
            }
            store.persist(site.path("permit.json"), permit)
            return permit


def launch(site: Site) -> None:
    with store.lock(site.path("service.lock"), fcntl.LOCK_SH) as gate:
        permit_file = site.path("permit.json")
        store.require(permit_file.is_file(), "managed service inhibited")
        permit = store.json_file(permit_file)
        target = permit["target"]
        store.require(
            target != site.path("restore.json").exists(), "permit disagrees with rollback progress"
        )
        record_path, record = _service_record(site, target)
        identity = record["identity"]
        store.require(
            permit["basis"] == store.digest(record_path) and permit["root"] == identity["root_id"],
            "launch permit names a different verified root",
        )
        _check_pair(site, target, identity)
        store.require(
            site.runtime(target) == permit["runtime"], "installed runtime changed since admission"
        )
        os.set_inheritable(gate, True)
        python = site.new if target else site.old
        os.execv(python, [str(python), "-I", "-m", "dsl41", "run", "--config", str(site.config)])


def _no_target_work(site: Site, identity: Json) -> None:
    with store.inspect(site.root / "engine.db") as db:
        meta = store.meta(db)
        store.require(
            all(meta[key] == identity[key] for key in ("root_id", "baseline_id")),
            "rollback found a different live root",
        )
        state = meta["state_version"]
        store.require(state in ("29", "30"), "rollback found a foreign state version")
        cut = identity["last_source_seq"]
        if state == "29":
            last = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'journal'").fetchone()
            store.require(last == (cut,), "v29 advanced beyond the sealed cut")
            return
        low, high, count = db.execute("SELECT MIN(seq), MAX(seq), COUNT(*) FROM journal").fetchone()
        last = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'journal'").fetchone()
        store.require(
            last == (high,) and low is not None and low <= cut and count == high - low + 1,
            "post-cut journal is incomplete; cannot rule out workload",
        )
        store.require(
            db.execute(
                "SELECT 1 FROM journal WHERE seq > ? AND kind IN ('dispatch', 'dispatch_pending') LIMIT 1",
                (cut,),
            ).fetchone()
            is None,
            "post-cut work exists; restore requires external reconciliation",
        )


def rollback(site: Site) -> Json:
    with store.lock(site.path("service.lock")):
        store.require(not site.path("permit.json").exists(), "inhibit the service before rollback")
        store.require(
            not site.path("released.json").exists(), "workload release prevents unattended rollback"
        )
        source = store.json_file(site.path("source.json"))
        store.require(
            source["site"] == site.binding(), "site bindings changed since the source seal"
        )
        site.runtime(False)
        backup, progress = site.path("backup"), site.path("restore.json")
        sealed = source["backup"]
        store.require(store.manifest(backup) == sealed, "sealed backup changed")
        seal = store.digest(site.path("source.json"))
        if not progress.exists():
            with store.lock(site.root / "leader.lock"), store.lock(site.root / "archive.db.lock"):
                _no_target_work(site, source["identity"])
                shelf = _rollback_topology(site)
                store.persist(progress, {"source": seal, "sibling": str(shelf)})
        else:
            shelf = _rollback_topology(site, restoring=True)
            store.require(
                store.json_file(progress) == {"source": seal, "sibling": str(shelf)},
                "rollback marker names a different source or restore sibling",
            )
        shelf.mkdir(mode=0o700, exist_ok=True)
        store.sync_dir(shelf.parent)
        _rollback_topology(site, restoring=True)
        staged, old_root = shelf / "restore-root", shelf / "withdrawn-root"
        if not old_root.exists():
            store.clone_root(backup, staged, sealed)
            site.root.rename(old_root)
            store.sync_dir(site.root.parent)
            store.sync_dir(shelf)
        if not site.root.exists():
            store.require(store.manifest(staged) == sealed, "restore staging changed")
            staged.rename(site.root)
            store.sync_dir(site.root.parent)
            store.sync_dir(shelf)
        store.require(store.manifest(site.root) == sealed, "restored root differs from the backup")
        _check_pair(site, False, source["identity"])
        result = {
            "source": seal,
            "root": str(site.root),
            "withdrawn": str(old_root),
            "site": site.service_binding(False),
            "identity": _service_identity(source["identity"]),
        }
        store.persist(site.path("restored.json"), result)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, help="absolute path to the cold-upgrade site TOML")
    commands = parser.add_subparsers(dest="mode", required=True)
    describe = commands.add_parser("identify", help="print installed runtime digest and formats")
    describe.add_argument("--python", type=Path, default=Path(sys.executable))
    installation = commands.add_parser("upgrade", help="upgrade the stopped installation's root")
    installation.add_argument("--config", type=Path, required=True)
    for name, description in (
        ("holds", "record and apply the selected maintenance holds on v29"),
        ("inhibit", "inhibit managed starts after the service drains"),
        ("check", "read the stopped v29 eligibility evidence"),
        ("convert", "verify the backup, catch up the archive and apply both migrations"),
        ("admit", "permit startup on the verified pair without releasing work"),
        ("launch", "validate the permit and exec the selected installed runtime"),
        ("release", "release recorded maintenance holds and qualify watcher activation"),
        ("rollback", "restore the complete v29 root before workload release"),
    ):
        commands.add_parser(name, help=description)
    args = parser.parse_args()
    try:
        result: Json | None
        if args.mode == "identify":
            result = identify(args.python)
        elif args.mode == "upgrade":
            from .upgrade import upgrade

            result = upgrade(_absolute(str(args.config), "--config"))
        else:
            from .watch import holds, release

            if args.site is None:
                parser.error("--site is required for this command")
            site = Site.read(_absolute(str(args.site), "--site"))
            command = {
                "holds": holds,
                "inhibit": inhibit,
                "check": check,
                "convert": convert,
                "admit": admit,
                "launch": launch,
                "release": release,
                "rollback": rollback,
            }
            result = command[args.mode](site)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (
        ControlClientError,
        EngineError,
        RereadRefused,
        RuntimeError,
        ValueError,
        OSError,
        KeyError,
        sqlite3.Error,
    ) as exc:
        print(f"dsl41-cold {args.mode}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
