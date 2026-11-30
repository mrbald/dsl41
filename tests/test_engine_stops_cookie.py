"""The engine's reads of the marker every process of a command attempt carries
(`DSL41_COOKIE=<root_id>.<run id>`), on Linux only, each with two scans 50 ms apart and a plain
`os.kill` (DL-576, DL-580).

A live engine signals no command: its wrapper does (DL-576). A wrapper lost while the engine runs
has its command found by the marker and KILLed (`EngineStops.end_lost`). At an engine start on a
run root with a store, before it serves, what carries the run root's marker gets TERM, the grace
and KILL (`EngineStops.startup_scan`, DL-580).

The units drive those functions through stand-ins for the scan, the signal and the sleep, on any
host. The scenarios run against real wrappers on the real clock, on Linux only. Readiness comes
from the child (a marker it writes once it is ready), never from a fixed sleep. Assertions read
the recorded order and the sleeps asked for, never elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_engine_stops import (
    _finish,
    _jil,
    _kinds,
    _plans,
    _script,
    _spawned,
    _start,
    _start_jobs,
    _until,
)

from dsl41 import runner_procid, runner_stops
from dsl41.ir import lower_source
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_startup import start_run
from dsl41.runner_stops import AttemptFacts

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the process cookie is read on Linux only"
)

T0 = datetime(2026, 7, 1, 8, 0)
RUN_ID = "5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10"
OTHER_ID = "0f6a8f4c-1c2d-4b5e-8f90-a1b2c3d4e5f6"
COOKIE = runner_procid.cookie("inst", RUN_ID)
PGID = 2**22 + 7
SPAWN = {
    "version": 1,
    "run_id": RUN_ID,
    "job": "j",
    "run_number": 1,
    "command_pgid": PGID,
    "command_pid": PGID,
    "command_start_time": "t",
    "wrapper_pid": 41,
    "wrapper_start_time": "ticks:41",
}
_JIL = "insert_job: j\njob_type: c\ncommand: sleep 30\n"


def _found(*pids: int, run_id: str = RUN_ID, error: int | None = None) -> runner_procid.Ours:
    return runner_procid.Ours({pid: run_id for pid in pids}, 0, error)


def _engine(tmp_path: Path, term_s: float = 0.05) -> Engine:
    return start_run(
        lower_source(_JIL),
        tmp_path / "run",
        clock=VirtualClock(start=T0),
        adapters={"CMD": FakeAdapter(default=None)},
        settings=EngineSettings(grace_term_s=term_s, grace_kill_s=0.1),
    )


def _close(engine: Engine) -> None:
    assert engine.journal is not None
    engine.journal.close()


def _adopt(engine: Engine, attempt: str = RUN_ID, cookie: str | None = COOKIE) -> None:
    env = {} if cookie is None else {"DSL41_COOKIE": cookie}
    engine.adopt_attempt(
        AttemptFacts(
            attempt,
            "j",
            1,
            1,
            Path("/nonexistent"),
            {"DSL41_SCHEDULED_AT": T0.isoformat(), **(env)},
        )
    )
    engine.stops.scan_available = True


class _Procs:
    """A stand-in box of processes that carry the run root's marker, each of which may ignore
    TERM. The scan reads it and the start-up function's signals act on it, so a TERM or a KILL
    changes what the next scan finds; no real process is read or signalled."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **procs: bool) -> None:
        #: pid -> ignores TERM
        self.procs = {int(pid[1:]): ignores for pid, ignores in procs.items()}
        self.sent: list[tuple[int, int]] = []
        monkeypatch.setattr(runner_procid, "ours", self._ours)
        monkeypatch.setattr(runner_stops, "_signal_each", self._signal)

    def _ours(self, _prefix: str) -> runner_procid.Ours:
        return runner_procid.Ours(dict.fromkeys(self.procs, RUN_ID))

    def _signal(self, pids: object, sig: int) -> tuple[set[int], dict[int, str]]:
        sent = set()
        for pid in sorted(pids):  # type: ignore[call-overload]
            self.sent.append((pid, sig))
            if pid in self.procs:
                sent.add(pid)
                if sig == signal.SIGKILL or not self.procs[pid]:
                    del self.procs[pid]
        return sent, {}


# ------------------------------------------------------------------- the start-up function


class _Startup:
    """Scripted scans, signals, sleeps and clock for one `startup_scan`: each scan takes the
    next of `scans` (the last one repeats), each signal is recorded and may be refused, and each
    sleep asked for is recorded and moves the injected clock by as much, so the grace runs on
    the same clock the sleeps move."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *scans: runner_procid.Ours) -> None:
        self.scans = list(scans)
        self.prefixes: list[str] = []
        self.sent: list[tuple[int, int]] = []
        self.slept: list[float] = []
        self.now = 1000.0
        #: the clock at each scan
        self.scanned_at: list[float] = []
        self.refuse: dict[tuple[int, int], int] = {}
        #: how long each scan takes on the injected clock, in order (none after the list)
        self.costs: list[float] = []
        #: what the function answered: each pid a scan found, with its run id
        self.found: dict[int, str] = {}
        monkeypatch.setattr(runner_procid, "ours", self._ours)
        monkeypatch.setattr(runner_stops.os, "kill", self._kill)

    def _ours(self, prefix: str) -> runner_procid.Ours:
        self.prefixes.append(prefix)
        self.scanned_at.append(self.now)
        self.now += self.costs.pop(0) if self.costs else 0.0
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]

    def _kill(self, pid: int, sig: int) -> None:
        if (pid, sig) in self.refuse:
            raise OSError(self.refuse[pid, sig], os.strerror(self.refuse[pid, sig]))
        self.sent.append((pid, sig))

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now

    def run(self, tmp_path: Path, *, available: bool = True, term_s: float = 30.0) -> Engine:
        async def scenario() -> Engine:
            engine = _engine(tmp_path, term_s)
            try:
                engine.stops.scan_available = available
                self.found = await engine.stops.startup_scan(sleep=self.sleep, clock=self.clock)
            finally:
                await engine.shutdown()
                _close(engine)
            return engine

        return asyncio.run(scenario())


def _lines(capfd: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capfd.readouterr().err.splitlines() if line.startswith("dsl41: ")]


LINE = "dsl41: start-up scan of this run root's marker: "
GAP = runner_stops.LOOK_GAP_S


def test_nothing_found_means_no_wait_and_no_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580: the two scans of the run root's marker, `LOOK_GAP_S` apart, find nothing: no
    signal, no grace and no line. The one sleep asked for is the gap between the scans."""
    world = _Startup(monkeypatch, _found())
    capfd.readouterr()
    engine = world.run(tmp_path)
    assert world.prefixes == [f"{engine.root_id}.", f"{engine.root_id}."]
    assert world.slept == [GAP] and world.sent == []
    assert _lines(capfd) == []


def test_off_linux_the_start_up_function_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580: where the marker cannot be read the function makes no scan, no sleep and no
    signal."""
    world = _Startup(monkeypatch, _found(7))
    world.run(tmp_path, available=False)
    assert (world.prefixes, world.slept, world.sent, world.found) == ([], [], [], {})


def test_a_process_only_the_second_scan_finds_is_ended_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580, BUG-32: a process inside an `exec` at the first scan is found by the second;
    the union is TERMed. Two polls in a row that find nothing end the wait, the first right
    after the TERM and the second `LOOK_GAP_S` later, so no KILL goes, and the one line names
    the pids sent the TERM and their run ids."""
    world = _Startup(monkeypatch, _found(11), _found(12, run_id=OTHER_ID), _found())
    capfd.readouterr()
    world.run(tmp_path)
    assert world.sent == [(11, signal.SIGTERM), (12, signal.SIGTERM)]
    assert world.slept == [GAP, GAP]
    assert world.found == {11: RUN_ID, 12: OTHER_ID}
    assert _lines(capfd) == [f"{LINE}TERM sent to pids 11 12 (run ids {OTHER_ID}, {RUN_ID})"]


def test_one_empty_poll_is_not_taken_for_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580, BUG-32 in the grace: 31 reads empty in one poll and is there in the next, as a
    process inside an `exec` reads. One empty poll does not end the wait; 31 gets KILL at the
    grace's end."""
    world = _Startup(monkeypatch, _found(31), _found(31), _found(31), _found(), _found(31))
    world.run(tmp_path, term_s=0.125)
    assert world.sent == [(31, signal.SIGTERM), (31, signal.SIGKILL)]


def test_what_outlives_the_grace_gets_kill_from_the_last_two_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580: 21 ignores TERM. The grace polls every `LOOK_GAP_S`, the last sleep asking only
    for what is left of it, so its last poll is at the deadline. 21 reads empty in that poll and
    22 appears only there; KILL goes to the union of the last two polls, 21 and 22, at the
    deadline, which the last poll alone would not give."""
    world = _Startup(
        monkeypatch, _found(21), _found(21), _found(21), _found(21), _found(21), _found(22)
    )
    capfd.readouterr()
    world.run(tmp_path, term_s=0.125)
    assert world.slept[0] == GAP and world.slept[1:3] == [GAP, GAP]
    assert world.slept[3] == pytest.approx(0.025) and len(world.slept) == 4
    assert world.scanned_at[-1] == pytest.approx(world.scanned_at[2] + 0.125)
    assert world.sent == [(21, signal.SIGTERM), (21, signal.SIGKILL), (22, signal.SIGKILL)]
    assert _lines(capfd) == [
        f"{LINE}TERM sent to pids 21; KILL sent to pids 21 22 (run ids {RUN_ID})"
    ]


@pytest.mark.parametrize("first", ["found", "failed"])
def test_a_grace_its_first_poll_uses_up_still_kills_the_union_of_two_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """DL-580: the first poll after the TERM takes longer than the whole grace. A second poll
    follows at once, with no sleep asked for, and KILL goes to the union of the two: disjoint
    pids both get it, and after a failed first poll the good one's pids get it."""
    poll = _found(51) if first == "found" else _found(error=errno.EIO)
    world = _Startup(monkeypatch, _found(51), _found(51), poll, _found(52))
    world.costs = [0.0, 0.0, 0.02]
    world.run(tmp_path, term_s=0.01)
    assert world.slept == [GAP]  # the start's gap; the grace asked for no sleep
    assert len(world.prefixes) == 4
    kills = (
        [(52, signal.SIGKILL)]
        if first == "failed"
        else [(51, signal.SIGKILL), (52, signal.SIGKILL)]
    )
    assert world.sent == [(51, signal.SIGTERM), *kills]


def test_a_failed_scan_or_signal_is_one_line_and_nothing_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580: a scan cut short is one line, each distinct error once; what it found still
    counts, and a failed poll during the grace never counts as finding nothing. A signal
    refused is one line; a pid gone before its signal is no failure. Nothing is retried or
    held."""
    world = _Startup(
        monkeypatch,
        _found(31, error=errno.EMFILE),
        _found(32, 33),
        _found(error=errno.EMFILE),
        _found(),
        _found(error=errno.EMFILE),
        _found(),
        _found(),
    )
    world.refuse = {(32, signal.SIGTERM): errno.EPERM, (33, signal.SIGTERM): errno.ESRCH}
    capfd.readouterr()
    world.run(tmp_path)
    assert world.sent == [(31, signal.SIGTERM)]
    assert world.slept == [GAP] * 5
    assert _lines(capfd) == [
        f"{LINE}TERM sent to pids 31 (run ids {RUN_ID})",
        "dsl41: pid 32: TERM not sent: EPERM",
        "dsl41: a scan of /proc for this run root's processes failed: EMFILE, so what carries"
        " its marker may be left",
    ]


def test_a_failed_scan_that_finds_nothing_waits_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580: both scans fail and find nothing: one line, no signal and no grace."""
    world = _Startup(monkeypatch, _found(error=errno.EIO))
    capfd.readouterr()
    world.run(tmp_path)
    assert (world.sent, world.slept) == ([], [GAP])
    assert _lines(capfd) == [
        "dsl41: a scan of /proc for this run root's processes failed: EIO, so what carries"
        " its marker may be left"
    ]


def test_a_kill_refused_is_its_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-580: a KILL refused at the end of the grace is one line beside the one that names
    what the signals were sent to."""
    world = _Startup(monkeypatch, _found(41))
    world.refuse = {(41, signal.SIGKILL): errno.EPERM}
    capfd.readouterr()
    world.run(tmp_path, term_s=0.125)
    assert world.sent == [(41, signal.SIGTERM)]
    assert _lines(capfd) == [
        f"{LINE}TERM sent to pids 41 (run ids {RUN_ID})",
        "dsl41: pid 41: KILL not sent: EPERM",
    ]


def test_a_signal_goes_by_a_plain_kill_and_a_gone_pid_is_no_failure() -> None:
    """DL-580, on any host: `_signal_each` sends the signal with `os.kill`; a pid gone is
    neither sent nor failed."""
    child = subprocess.Popen(["sleep", "30"])
    try:
        sent, failed = runner_stops._signal_each([child.pid], signal.SIGTERM)
        assert (sent, failed) == ({child.pid}, {})
        assert child.wait(5) == -signal.SIGTERM
        assert runner_stops._signal_each([child.pid], signal.SIGKILL) == (set(), {})
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_a_slow_scan_of_proc_is_logged_once_per_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_reads, capsys: pytest.CaptureFixture[str]
) -> None:
    """DL-572: the engine's reads of `/proc` are timed where it calls them, one line for each
    scan and none for each pid."""
    world = _Startup(monkeypatch, _found())
    capsys.readouterr()
    world.run(tmp_path)
    lines = [line for line in capsys.readouterr().err.splitlines() if "slow:" in line]
    assert (
        lines
        == [
            "dsl41: WARNING: slow: scanning /proc for the processes of this run root took 10.0 s"
            " (over 3 s)"
        ]
        * 2
    )


# ------------------------------------------------------------------- a lost wrapper


async def _written(path: Path) -> int:
    """Readiness from the child: the pid it wrote once it was ready."""
    await _until(lambda: path.exists() and path.read_text().strip() != "")
    return int(path.read_text().split()[0])


def _live(pid: int) -> bool:
    """A process that is running, not a zombie its parent has not reaped."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] != b"Z"
    except OSError:
        return False


def _kill(*paths: Path) -> None:
    for path in paths:
        with contextlib.suppress(ProcessLookupError, ValueError, FileNotFoundError):
            os.kill(int(path.read_text().split()[0]), signal.SIGKILL)


#: a TERM-ignoring child in the leader's group that writes its pid once it ignores TERM
_STUBBORN = "/bin/sh -c \"trap '' TERM; echo \\$\\$ > {file}; exec sleep 30\" &\n"
#: the leader waits for the child's marker, then exits 0
_THEN_EXIT = "while [ ! -s {file} ]; do sleep 0.01; done\nexit 0\n"
#: the first run leaves the child; a later run of the job only exits 0
_FIRST_ONLY = "if [ -e {flag} ]; then exit 0; fi\ntouch {flag}\n"

_MAIN_THREAD_EXITS = """
import ctypes, os, sys, threading, time
def worker():
    while open("/proc/self/stat").read().rsplit(")", 1)[1].split()[0] != "Z":
        time.sleep(0.01)
    open(sys.argv[1], "w").write(str(os.getpid()))
    time.sleep(30)
threading.Thread(target=worker).start()
while len(sys.argv) > 2 and not os.path.exists(sys.argv[2]):  # the test's go, when it gives one
    time.sleep(0.01)
ctypes.CDLL(None).pthread_exit(None)
"""


def test_a_lost_wrapper_s_command_is_found_by_its_marker_twice_and_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """DL-576: a wrapper that exits with no record and that the engine did not kill is lost.
    The processes carrying the attempt's marker are read twice, 50 ms apart, and each one
    found in either look is KILLed with a plain `os.kill`; nothing else is signalled."""
    looks = [_found(42), _found(42, 43)]
    killed: list[tuple[int, int]] = []
    slept: list[float] = []
    monkeypatch.setattr(runner_procid, "ours", lambda cookie: looks.pop(0))
    monkeypatch.setattr(runner_stops.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(runner_stops.time, "sleep", slept.append)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        engine.stops.end_lost(RUN_ID)
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    assert slept == [runner_stops.LOOK_GAP_S] and looks == []
    assert sorted(killed) == [(42, signal.SIGKILL), (43, signal.SIGKILL)]
    assert "j.1.1: the wrapper exited with no record; KILLed what carried its marker" in (
        capfd.readouterr().err
    )


@pytest.mark.parametrize("case", ["refused", "scan_failed", "nothing", "ended"])
def test_a_lost_wrapper_s_line_says_what_was_not_killed_and_a_failed_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """DL-576: the lost wrapper's one log line says what happened. A pid whose KILL was refused
    is named as not killed, and one that ended before its KILL is not named; a look that failed
    names its error and the line does not say KILLed. Pids found that had all ended by their
    KILL, and looks that found nothing, each say so. Nothing is retried or held."""
    looks = {
        "refused": [_found(42), _found(42, 43, 44)],
        "scan_failed": [_found(error=errno.EIO), _found(error=errno.EIO)],
        "nothing": [_found(), _found()],
        "ended": [_found(44), _found(44)],
    }[case]
    killed: list[int] = []

    def kill(pid: int, sig: int) -> None:
        if pid == 43:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        if pid == 44:
            raise ProcessLookupError(errno.ESRCH, "No such process")  # it ended meanwhile
        killed.append(pid)

    monkeypatch.setattr(runner_procid, "ours", lambda cookie: looks.pop(0))
    monkeypatch.setattr(runner_stops.os, "kill", kill)
    monkeypatch.setattr(runner_stops.time, "sleep", lambda _s: None)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        engine.stops.end_lost(RUN_ID)
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    err = capfd.readouterr().err
    [line] = [x for x in err.splitlines() if "the wrapper exited with no record" in x]
    if case == "refused":
        assert killed == [42]
        assert line.endswith("KILLed what carried its marker (pids 42); pid 43 not killed: EPERM")
    elif case == "scan_failed":
        assert killed == [] and "KILLed" not in line
        assert line.endswith("the scan failed: EIO, so what carries its marker may be left")
    elif case == "ended":
        assert killed == [] and "KILLed" not in line
        assert line.endswith("; what carried its marker had ended")
    else:
        assert killed == [] and line.endswith("; nothing carried its marker")


def test_a_lost_wrapper_off_linux_or_one_the_engine_killed_looks_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off Linux nothing is looked for; a wrapper the engine killed before it had its spec line
    launched nothing, so nothing is looked for either (DL-575, DL-576)."""
    from dsl41.runner_adapters import Launch

    def scan(_cookie: str) -> runner_procid.Ours:
        raise AssertionError("no scan")

    monkeypatch.setattr(runner_procid, "ours", scan)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        engine.stops.scan_available = False
        engine.stops.end_lost(RUN_ID)
        engine.stops.scan_available = True
        launch = Launch(SimpleNamespace())  # type: ignore[arg-type]
        launch.killed = True
        engine.attempt_facts(RUN_ID).launch = launch
        engine.stops.end_lost(RUN_ID)
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())


@linux_only
def test_a_wrapper_killed_mid_run_has_its_command_ended_and_the_attempt_reruns(
    tmp_path: Path,
) -> None:
    """DL-576 rule 8, on real processes: the wrapper is killed with SIGKILL while its command
    runs. The command, which carries the attempt's marker, is found and KILLed, the attempt is
    `unobservable` with cause `wrapper_lost`, and the interruption rule reruns the job."""
    run_root, childfile = tmp_path / "run", tmp_path / "child"
    first = _FIRST_ONLY.format(flag=tmp_path / "flag")
    body = first + f"echo $$ > {childfile}\nexec sleep 30\n"
    text = _jil({"j": _script(tmp_path, "runs", body)})

    async def scenario() -> int:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        command = await _written(childfile)
        await _spawned(run_root, "j")
        view = engine.attempt_view("j")
        assert view is not None
        launch = engine.attempt_facts(str(view["run_id"])).launch
        assert launch is not None and launch.proc is not None
        os.kill(launch.proc.pid, signal.SIGKILL)
        await _until(lambda: len(_kinds(run_root, "outcome")) >= 2)
        await engine.request_stop()
        await _finish(engine, loop)
        return command

    try:
        command = asyncio.run(scenario())
        assert not _live(command)
    finally:
        _kill(childfile)
    lost, rerun = _kinds(run_root, "outcome")[:2]
    assert (lost["outcome"], lost["cause"]) == ("unobservable", "wrapper_lost")
    assert rerun["outcome"] == "natural"
    assert [p["plan"] for p in _plans(run_root)][:1] == ["rerun"]
