"""The process cookie's primitives: the scan of /proc for the marker (`runner_procid.ours`) and
the /proc group check. The engine signals what a scan found with a plain `os.kill` (DL-580).

The platform arms run against a stand-in /proc tree and a stand-in `sys`, so they hold on
any host; the real-process twins run on Linux only, where the cookie is read."""

from __future__ import annotations

import errno
import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dsl41 import runner_procid as procid

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the process cookie is read on Linux only"
)

RUN_ID = "5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10"
OTHER_ID = "0f6a8f4c-1c2d-4b5e-8f90-a1b2c3d4e5f6"
#: the scanning process's pid in a stand-in /proc tree: outside every fixture pid, so the real
#: pid of this test process, whatever it is, never meets a fixture's
SELF = 999_999


def _platform(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(procid, "sys", SimpleNamespace(platform=name))


def _stat(pid: int, state: str, pgrp: int, start: int, threads: int = 1) -> bytes:
    """A /proc/<pid>/stat line: field 3 the state, 5 the pgrp, 20 the threads, 22 the start."""
    fields = {5: str(pgrp), 20: str(threads), 22: str(start)}
    rest = " ".join(fields.get(n, "0") for n in range(4, 25))
    return f"{pid} (a b) c) {state} {rest}\n".encode("ascii")


def _proc(root: Path, pid: int, *, environ: bytes | None, stat: bytes | None) -> Path:
    entry = root / str(pid)
    entry.mkdir()
    if environ is not None:
        (entry / "environ").write_bytes(environ)
    if stat is not None:
        (entry / "stat").write_bytes(stat)
    return entry


def _env(**variables: str) -> bytes:
    return b"".join(f"{k}={v}".encode() + b"\0" for k, v in variables.items())


# ------------------------------------------------------------------- the scan


def test_the_scan_finds_each_process_carrying_the_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a pid directory of this uid whose `DSL41_COOKIE` starts with the prefix is found,
    with its run id and start token. One whose `environ` it may not read is counted: the
    kernel's shape for a non-dumpable process, its directory keeping the task's uid
    (`task_dump_owner`) and `environ` unreadable (Opus m1; the real one is
    `test_a_non_dumpable_process_is_counted_unreadable`). One gone meanwhile (no environ) and a
    zombie (no environment left) are not found."""
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    mine = procid.cookie("inst", RUN_ID)
    _proc(tmp_path, 11, environ=_env(HOME="/h", DSL41_COOKIE=mine), stat=_stat(11, "S", 11, 900))
    _proc(tmp_path, 12, environ=_env(DSL41_COOKIE="other." + OTHER_ID), stat=_stat(12, "S", 9, 5))
    _proc(tmp_path, 13, environ=_env(HOME="/h"), stat=_stat(13, "S", 11, 7))
    _proc(tmp_path, 14, environ=b"", stat=_stat(14, "Z", 11, 8))  # a zombie
    _proc(tmp_path, 15, environ=None, stat=None)  # gone between the listing and the read
    (tmp_path / "self").mkdir()
    unreadable = _proc(tmp_path, 17, environ=_env(DSL41_COOKIE=mine), stat=_stat(17, "S", 1, 1))
    (unreadable / "environ").chmod(0)
    try:
        scan = procid.ours("inst.", me=SELF)
    finally:
        (unreadable / "environ").chmod(0o600)
    assert scan is not None
    assert scan.pids == {11: RUN_ID}
    assert scan.skipped == (0 if os.geteuid() == 0 else 1)
    other = procid.ours("other.", me=SELF)
    assert other is not None and other.pids == {12: OTHER_ID}
    other_uid = os.getuid() + 1
    monkeypatch.setattr(procid.os, "getuid", lambda: other_uid)
    stranger = procid.ours("", me=SELF)
    assert stranger is not None and stranger.pids == {}  # another uid's processes


@pytest.mark.parametrize("where", ["directory", "environ"])
def test_a_read_that_fails_for_another_reason_cuts_the_scan_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Opus M3, Astra B3: only ENOENT and ESRCH mean a process ended while it was read. Any
    other failure (EMFILE here) cuts the scan short with its errno, so its caller knows
    nothing from it; ESRCH at the same place is a process gone."""
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    mine = procid.cookie("inst", RUN_ID)
    _proc(tmp_path, 31, environ=_env(DSL41_COOKIE=mine), stat=_stat(31, "S", 31, 3))
    real_open = os.open
    failure = [errno.EMFILE]

    def failing(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        name = os.fspath(path)
        if name == (str(tmp_path / "31") if where == "directory" else where):
            raise OSError(failure[0], os.strerror(failure[0]))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(procid.os, "open", failing)
    failed = procid.ours("inst.", me=SELF)
    assert failed is not None and (failed.pids, failed.error) == ({}, errno.EMFILE)
    failure[0] = errno.ESRCH
    gone = procid.ours("inst.", me=SELF)
    assert gone is not None and (gone.pids, gone.error) == ({}, None)


def test_the_scan_reads_no_stat_and_never_finds_this_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580: the marker is the one proof, so the scan reads no start token. Every `stat` open
    fails, and each readable matching `environ` still answers its pid and run id; the scan goes
    on past each. This process carries the marker too and is never in the answer, so an engine
    started by a job's descendant does not signal itself."""
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    mine = procid.cookie("inst", RUN_ID)
    for pid in (41, 42, SELF):
        _proc(tmp_path, pid, environ=_env(DSL41_COOKIE=mine), stat=_stat(pid, "S", pid, 1))
    real_open = os.open
    opened: list[str] = []

    def no_stat(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(os.fspath(path))
        if os.fspath(path) == "stat":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(procid.os, "open", no_stat)
    scan = procid.ours("inst.", me=SELF)
    assert (scan.pids, scan.error) == ({41: RUN_ID, 42: RUN_ID}, None)
    assert "stat" not in opened and str(tmp_path / str(SELF)) not in opened


def test_the_scan_leaves_out_the_real_pid_of_its_process_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580: with no `me` given, the scan leaves out `os.getpid()`. The stand-in tree holds that
    one entry alone, so no fixture pid can meet it."""
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    mine = procid.cookie("inst", RUN_ID)
    me = os.getpid()
    _proc(tmp_path, me, environ=_env(DSL41_COOKIE=mine), stat=_stat(me, "S", me, 1))
    assert procid.ours("inst.").pids == {}
    assert procid.ours("inst.", me=me + 1).pids == {me: RUN_ID}


def test_a_foreign_process_hidden_by_hidepid_is_not_a_failed_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus r3-M1: under `hidepid=noaccess` (systemd `ProtectProc=noaccess`) another uid's
    /proc/<pid> cannot be opened (EPERM). This uid can always open its own entries, so the
    denial means a process that is not ours: skipped and counted, never a failed scan, and our
    own cookie process is still found."""
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    mine = procid.cookie("inst", RUN_ID)
    _proc(tmp_path, 11, environ=_env(DSL41_COOKIE=mine), stat=_stat(11, "S", 11, 900))
    _proc(tmp_path, 12, environ=_env(HOME="/h"), stat=_stat(12, "S", 12, 5))
    real_open = os.open

    def hidden(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fspath(path) == str(tmp_path / "12"):
            raise PermissionError(errno.EPERM, "hidepid")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(procid.os, "open", hidden)
    scan = procid.ours("inst.", me=SELF)
    assert scan is not None
    assert (scan.pids, scan.skipped, scan.error) == ({11: RUN_ID}, 1, None)


@pytest.mark.parametrize(
    ("error", "members"),
    [(errno.EIO, None), (errno.EMFILE, None), (errno.ENOENT, {}), (errno.EACCES, {})],
    ids=["eio", "emfile", "gone", "foreign"],
)
def test_the_group_reader_classifies_a_stat_error_as_the_scan_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int, members: Any
) -> None:
    """Astra M4: one classification for both readers (`proc_entry_error`). An EIO or EMFILE
    on a member's stat is a failed group reading (None), never a member gone; ENOENT is a
    process gone and EACCES one that is not ours, both skipped."""
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    _proc(tmp_path, 51, environ=None, stat=_stat(51, "S", 40, 1))

    def failing(path: Any, *args: Any, **kwargs: Any) -> Any:
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(procid, "open", failing, raising=False)
    assert procid.linux_group_pids(40) == members
    assert procid.linux_group_has_live_member(40) is (members is None)
    assert procid._linux_stat_fields(51) is None  # a token check reads it as not the process


@linux_only
def test_a_non_dumpable_process_is_counted_unreadable(tmp_path: Path) -> None:
    """Opus m1, confirmed on the kernel: a process that calls `prctl(PR_SET_DUMPABLE, 0)`
    keeps this uid on its /proc directory, its `environ` read is refused, and the scan counts
    it in `skipped` instead of finding it."""
    ready = tmp_path / "ready"
    program = (
        "import ctypes,time;ctypes.CDLL(None).prctl(4,0,0,0,0);"
        f"open({str(ready)!r},'w').write('1');time.sleep(30)"
    )
    mine = procid.cookie("dumpable", RUN_ID)
    child = subprocess.Popen(
        [sys.executable, "-c", program], env={**os.environ, procid.COOKIE_ENV: mine}
    )
    try:
        _until_file(ready)
        assert os.stat(f"/proc/{child.pid}").st_uid == os.getuid()
        scan = procid.ours("dumpable.")
        assert scan is not None and child.pid not in scan.pids and scan.skipped >= 1
    finally:
        child.kill()
        child.wait()


def _until_file(path: Path) -> None:
    """Wait until a child wrote a non-empty marker: readiness comes from the child."""
    deadline = time.monotonic() + 10
    while not (path.exists() and path.read_text().strip()):
        assert time.monotonic() < deadline, f"{path} never written"
        time.sleep(0.01)


def test_the_scan_reports_a_missing_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(procid, "_PROC", str(tmp_path / "absent"))
    unlisted = procid.ours("", me=SELF)
    assert unlisted is not None and unlisted.error == errno.ENOENT


def test_the_proc_group_check_ignores_zombies_and_other_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner note 1: the group check reads /proc instead of parsing `ps`. A zombie member is
    no live member, a process whose main thread exited while a worker runs is (Astra B1);
    a /proc that cannot be listed proves nothing gone."""
    monkeypatch.setattr(procid, "_PROC", str(tmp_path))
    _proc(tmp_path, 21, environ=None, stat=_stat(21, "Z", 40, 1))
    _proc(tmp_path, 22, environ=None, stat=_stat(22, "S", 41, 1))
    _proc(tmp_path, 23, environ=None, stat=None)  # gone meanwhile
    (tmp_path / "net").mkdir()
    assert not procid.linux_group_has_live_member(40)
    assert procid.linux_group_has_live_member(41)
    assert not procid.linux_group_has_live_member(42)
    _proc(tmp_path, 24, environ=None, stat=_stat(24, "Z", 41, 9, threads=2))  # main thread gone
    assert procid.linux_group_pids(41) == {22: "ticks:1", 24: "ticks:9"}
    monkeypatch.setattr(procid, "_PROC", str(tmp_path / "absent"))
    assert procid.linux_group_has_live_member(40)
    assert procid.linux_group_pids(40) is None


@linux_only
def test_the_scan_finds_a_real_process_and_its_children() -> None:
    """O, DL-431: one scan finds both acknowledged cookies and excludes a stranger."""
    mine = procid.cookie("realscan", RUN_ID)
    env = {**os.environ, procid.COOKIE_ENV: mine}
    child_code = (
        "import os,signal;from pathlib import Path;"
        "cookie=('DSL41_COOKIE='+os.environ['DSL41_COOKIE']).encode();"
        "assert cookie in Path('/proc/self/environ').read_bytes().split(b'\\0');"
        "print(os.getpid(),flush=True);signal.pause()"
    )
    parent = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            "import subprocess,sys;"
            f"child=subprocess.Popen([sys.executable,'-I','-c',{child_code!r}]);child.wait()",
        ],
        env=env,
        stdout=-1,
        start_new_session=True,
    )
    stranger = subprocess.Popen(["sleep", "30"])
    child = None
    try:
        assert parent.stdout is not None
        # DL-431: a launched pid is not a published cookie; the child acknowledges its read.
        deadline = time.monotonic() + 5
        with selectors.DefaultSelector() as ready:
            ready.register(parent.stdout, selectors.EVENT_READ)
            assert ready.select(max(0, deadline - time.monotonic())), (
                "child cookie not acknowledged"
            )
        child = int(parent.stdout.readline())
        scan = procid.ours("realscan.")
        assert scan is not None and scan.error is None
        assert set(scan.pids) == {parent.pid, child}
        assert scan.pids[child] == RUN_ID
    finally:
        if child is not None:
            os.kill(child, signal.SIGKILL)
        try:
            parent.wait(5)
        except subprocess.TimeoutExpired:
            os.killpg(parent.pid, signal.SIGKILL)
            parent.wait(5)
        stranger.kill()
        stranger.wait(5)
        assert parent.stdout is not None
        parent.stdout.close()
