"""The engine's stops by the process group and the process cookie (`DSL41_COOKIE`): every process
of a command attempt carries `<root_id>.<run id>`, so where the cookie can be read (Linux)
the engine knows its own processes whatever their group.

A live engine signals no command: its wrapper does (DL-576). What a restart reads of an attempt
the engine that died left (`EngineStops.left`) is the recorded group's live members and the
processes carrying its cookie, both taken as reliable; a scan that fails is `unknown`. The
restart's ladder signals each process by itself. A wrapper lost while the engine runs has its
command found by the cookie and KILLed (`EngineStops.end_lost`).

The units drive those functions and the restart through stand-ins for the scan, on any host.
The scenarios run against real wrappers on the real clock, on Linux only.
Readiness comes from the child (a marker it writes once it is ready), never from a fixed sleep.
Assertions read the recorded order, never elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import signal
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from store_surgery import rows, update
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
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_startup import resume_run, start_run
from dsl41.runner_attempts import NO_GROUP
from dsl41.runner_stops import NOTHING_LEFT, AttemptFacts, Left

_ACTUAL_SIGNAL_OURS = runner_procid.signal_ours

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
    return runner_procid.Ours({pid: (run_id, f"ticks:{pid}") for pid in pids}, 0, error)


def _engine(tmp_path: Path, kill_s: float = 0.1) -> Engine:
    return start_run(
        lower_source(_JIL),
        tmp_path / "run",
        clock=VirtualClock(start=T0),
        adapters={"CMD": FakeAdapter(default=None)},
        settings=EngineSettings(grace_term_s=0.05, grace_kill_s=kill_s),
    )


def _close(engine: Engine) -> None:
    assert engine.journal is not None
    engine.journal.close()


class _World:
    """Stand-ins for what `left` reads (the scans in order, the leader's token check, the
    recorded group's members) and for the signals sent by pid, with the loop time of each."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.scans: list[runner_procid.Ours] = [_found()]
        self.leader = False
        self.group: dict[int, str] | None = {}
        self.sent: list[tuple[int, int]] = []
        self.killed_at: float | None = None
        monkeypatch.setattr(runner_procid, "ours", self._ours)
        monkeypatch.setattr(runner_procid, "verify_alive", lambda pid, _t: self._alive(pid))
        monkeypatch.setattr(runner_procid, "linux_group_pids", lambda _pgid: self.group)
        monkeypatch.setattr(runner_procid, "signal_ours", self._signal)

    def _ours(self, _prefix: str) -> runner_procid.Ours:
        return self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]

    def _alive(self, pid: int) -> bool:
        return self.leader if pid == PGID else False

    def _signal(self, pid: int, _start: str, sig: int, **_kwargs: Any) -> bool:
        self.sent.append((pid, sig))
        if sig == signal.SIGKILL:
            self.killed_at = asyncio.get_running_loop().time()
        return True

    @property
    def killed(self) -> list[int]:
        return [pid for pid, sig in self.sent if sig == signal.SIGKILL]


def _adopt(
    engine: Engine, attempt: str = RUN_ID, cookie: str | None = COOKIE, proven: bool = False
) -> None:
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
    engine.stops.note_boot({**SPAWN, "run_id": attempt})
    if proven:
        _prove(engine, attempt)


def _prove(engine: Engine, attempt: str = RUN_ID) -> None:
    """One reading while the recorded leader passes its start token: it proves the group, as
    the live engine's first reading at `spawn.json` does."""
    with pytest.MonkeyPatch.context() as leader:
        leader.setattr(runner_procid, "verify_alive", lambda *_: True)
        leader.setattr(runner_procid, "linux_group_pids", lambda pgid: {pgid: "t"})
        assert engine.stops.left(PGID, "t", attempt).alive


def test_no_scan_is_made_where_none_can_decide(tmp_path: Path) -> None:
    """spec-restart §3: where the cookie cannot be read (off Linux, `scan_available` false)
    the restart's reading makes no scan and answers None, on every host."""

    async def scenario() -> None:
        engine = _engine(tmp_path)
        try:
            engine.stops.scan_available = False
            assert engine.stops.scan() is None
        finally:
            await engine.shutdown()
            _close(engine)

    asyncio.run(scenario())


def test_what_is_left_is_the_group_and_the_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is left is the union of the recorded group's live members and the processes
    carrying the cookie, the wrapper left out. A reading proves a group the attempt's (its
    leader passes its token, a member carries the cookie) and the proof holds while the group
    has members; a group with members and no proof is never counted. A group recorded under
    another boot left nothing, and with no group recorded only a readable cookie can name a
    process."""
    world = _World(monkeypatch)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        stops = engine.stops
        _adopt(engine)
        world.scans = [_found(41, 42)]
        assert stops.left(PGID, "t") == Left("ours", {42: "ticks:42"}, "processes")
        world.leader, world.group = True, {PGID: "t", 50: "ticks:50"}
        assert set(stops.left(PGID, "t").pids) == {PGID, 50, 42}
        world.leader, world.scans, world.group = False, [_found()], {50: "ticks:50"}
        assert set(stops.left(PGID, "t").pids) == {50}  # proven while it has members
        world.group = {}
        assert stops.left(PGID, "t") is NOTHING_LEFT  # empty: the proof ends
        world.group = {50: "ticks:50"}
        assert stops.left(PGID, "t") is NOTHING_LEFT  # a stranger holds the group id
        world.scans = [_found(50)]
        assert set(stops.left(PGID, "t").pids) == {50}  # a member carries the cookie
        world.group = {}
        stops.left(PGID, "t")
        _prove(engine)
        world.scans, world.group = [_found()], {50: "ticks:50"}
        assert set(stops.left(PGID, "t").pids) == {50}  # a reading proved the group
        stops.note_cookie(OTHER_ID, {"DSL41_COOKIE": runner_procid.cookie("inst", OTHER_ID)})
        world.scans = [_found(41, run_id=OTHER_ID)]  # no spawn noted: no wrapper to leave out
        assert set(stops.left(PGID, "t", OTHER_ID).pids) == {41, 50}
        stops.note_boot({**SPAWN, "boot_id": "another boot"})
        assert stops.left(PGID, "t") is NOTHING_LEFT
        # with no group recorded only the cookie names a process: none read, nothing left
        assert stops.left(NO_GROUP, RUN_ID, "an attempt with no cookie") is NOTHING_LEFT
        stops.scan_available = False
        assert stops.left(NO_GROUP, RUN_ID, RUN_ID) is NOTHING_LEFT
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())


def test_a_failed_scan_is_unknown_and_still_names_the_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra B3: a scan cut short or a group listing that fails is `unknown`: alive, its note
    saying why, and the group's members are still named for the restart's ladder."""
    world = _World(monkeypatch)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine, proven=True)
        world.group = {50: "ticks:50"}
        world.scans = [_found(error=errno.EMFILE)]
        look = engine.stops.left(PGID, "t")
        assert look == Left("unknown", {50: "ticks:50"}, "scan failed: EMFILE")
        assert look.alive
        world.scans, world.group = [_found()], None
        assert engine.stops.left(PGID, "t").reason == "scan failed: EIO"
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())


def test_a_forgotten_attempt_leaves_nothing_in_the_stops(tmp_path: Path) -> None:
    """R3: everything the stops keep of an attempt goes where the engine forgets it."""

    async def scenario() -> None:
        engine = _engine(tmp_path)
        stops = engine.stops
        _adopt(engine, proven=True)
        stops.termed.add(RUN_ID)
        stops.forget(RUN_ID)
        kept = (stops._cookies, stops._spawns, stops._runs, stops._boots, stops._proven)
        assert all(not part for part in kept) and not stops.termed
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())


# ------------------------------------------------------------------- the pidfd gate


@pytest.mark.parametrize("pidfd", [True, False], ids=["pidfd", "no-pidfd"])
def test_the_engine_scans_with_either_primitive_and_names_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pidfd: bool
) -> None:
    """Linux scans with either primitive, probed once per engine start (DL-436).
    Repeated readings do not repeat the log line or the probe."""
    said: list[str] = []
    probes: list[bool] = []
    scans: list[str] = []

    def probe() -> bool:
        probes.append(pidfd)
        return pidfd

    def scan(prefix: str) -> runner_procid.Ours:
        scans.append(prefix)
        return _found()

    monkeypatch.setattr(runner_stops, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(runner_procid, "pidfd_supported", probe)
    monkeypatch.setattr(runner_procid, "ours", scan)
    monkeypatch.setattr(runner_stops, "best_effort_report", said.append)

    async def scenario() -> bool:
        engine = _engine(tmp_path)
        available = engine.stops.scan_available
        assert engine.stops.pidfd is pidfd
        for _ in range(2):
            assert engine.stops.scan() == _found()
        await engine.shutdown()
        _close(engine)
        return available

    assert asyncio.run(scenario())
    assert probes == [pidfd]
    assert len(scans) == 2
    primitive = "pidfd" if pidfd else "os.kill (start-token check)"
    assert said == [f"dsl41: cookie scan signalling: {primitive}"]


@pytest.mark.parametrize("pidfd", [True, False], ids=["pidfd", "no-pidfd"])
def test_cached_primitive_reaches_the_restart_s_reading_and_its_ladder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pidfd: bool
) -> None:
    """Every signal of a restart uses the engine's cached primitive (DL-436): the first
    reading's TERM, then the catch-up's ladder, whose KILL follows the grace."""
    world = _World(monkeypatch)
    monkeypatch.setattr(runner_stops, "sys", SimpleNamespace(platform="linux"))
    probes: list[bool] = []
    sent: list[tuple[int, int, bool]] = []

    def probe() -> bool:
        probes.append(pidfd)
        return pidfd

    def signal_ours(pid: int, _token: str, sig: int, *, pidfd: bool) -> bool:
        sent.append((pid, sig, pidfd))
        return True

    monkeypatch.setattr(runner_procid, "pidfd_supported", probe)
    monkeypatch.setattr(runner_procid, "signal_ours", signal_ours)
    run_root, dispatch = _open_with_cookie(tmp_path)
    run_id = dispatch["attempt"]
    world.scans = [_found(42, run_id=run_id)]

    async def scenario() -> None:
        engine = await resume_run(
            lower_source(_JIL),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
            settings=EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
        )
        try:
            assert engine.stops.pidfd is pidfd
            # the first reading's TERM, then the ladder's KILL, before the loop's first step
            assert sent == [(42, signal.SIGTERM, pidfd), (42, signal.SIGKILL, pidfd)]
            await engine.run_until_quiescent(T0)
            assert sent == [(42, signal.SIGTERM, pidfd), (42, signal.SIGKILL, pidfd)]
            assert probes == [pidfd, pidfd]
        finally:
            await engine.shutdown()
            _close(engine)

    asyncio.run(scenario())


def test_a_restart_cannot_fail_for_want_of_pidfd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without pidfd a restart's ladder TERMs and KILLs by pid after the token check
    (DL-436)."""
    me, token = PGID + 1, "ticks:91"
    sent: list[tuple[int, int]] = []
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.setattr(runner_stops, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(runner_procid, "proc_start_token", lambda _pid: token)
    monkeypatch.setattr(runner_procid.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(runner_procid, "linux_group_pids", lambda _pgid: {})
    found = runner_procid.Ours({me: (RUN_ID, token)})
    monkeypatch.setattr(runner_procid, "ours", lambda _prefix: found)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        engine.stops.pidfd = False
        await engine.stops.restart_ladder(RUN_ID, (PGID, "ticks:1"))
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    assert [(pid, sig) for pid, sig in sent if sig] == [(me, signal.SIGTERM), (me, signal.SIGKILL)]


# ------------------------------------------------------------------- the restart


def test_the_restart_never_reads_the_previous_engine_s_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling R3 (spec-restart §4, DL-433): the restart neither awaits nor watches a previous
    engine's wrapper. Its wrapper alive in this boot, an attempt with no record ends
    `engine_death` at its observation, and the wrapper's pid is never read."""
    read: list[int] = []

    def verify(pid: int, _token: str) -> bool:
        read.append(pid)
        return pid == 41  # the recorded wrapper lives; its command does not

    monkeypatch.setattr(runner_procid, "verify_alive", verify)
    monkeypatch.setattr(runner_stops.EngineStops, "scan", lambda _self: None)
    run_root, dispatch = _open_with_cookie(tmp_path)
    spool = Path(dispatch["spool"])
    spawn = {**SPAWN, "run_id": dispatch["attempt"], "boot_id": runner_procid.current_boot_id()}
    (spool / "spawn.json").write_text(json.dumps(spawn))

    async def scenario() -> None:
        engine = await resume_run(
            lower_source(_JIL),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
            settings=EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
        )
        engine.stops.scan_available = False
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    [outcome] = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert (outcome["outcome"], outcome["cause"]) == ("unobservable", "engine_death")
    assert 41 not in read


def _open_with_cookie(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """A store with one open command attempt whose dispatch holds a cookie."""
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _engine(tmp_path)
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    [(seq, dispatch)] = [(q, b) for q, k, b in rows(run_root) if k == "dispatch"]
    dispatch = {**dispatch, "env": {**dispatch["env"], "DSL41_COOKIE": COOKIE}}
    update(run_root, seq, dispatch)
    Path(dispatch["spool"]).mkdir(parents=True)
    return run_root, dispatch


class _Procs:
    """A stand-in box of processes: each has a group, may carry the attempt's cookie, may
    ignore TERM. The scan, the group reader, the leader's token and the signals read and act
    on it, so a TERM or a KILL changes what the next reading finds."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **procs: tuple[int, bool, bool]) -> None:
        #: pid -> (pgrp, carries the cookie, ignores TERM)
        self.procs = {int(pid[1:]): spec for pid, spec in procs.items()}
        self.sent: list[tuple[int, int]] = []
        self.group_failed = False
        monkeypatch.setattr(runner_procid, "ours", self._ours)
        monkeypatch.setattr(runner_procid, "linux_group_pids", self._group)
        #: the start token each pid shows; a pid not named shows `ticks:<pid>`
        self.tokens: dict[int, str] = {}
        #: called with each signal before it takes effect
        self.on_signal: Any = None
        monkeypatch.setattr(runner_procid, "verify_alive", self._verify)
        monkeypatch.setattr(runner_procid, "signal_ours", self._signal)

    def _verify(self, pid: int, token: str) -> bool:
        return pid in self.procs and self.tokens.get(pid, f"ticks:{pid}") == token

    def _ours(self, _prefix: str) -> runner_procid.Ours:
        cookied = {pid for pid, (_g, cookie, _i) in self.procs.items() if cookie}
        return runner_procid.Ours({pid: (RUN_ID, f"ticks:{pid}") for pid in cookied})

    def _group(self, pgid: int) -> dict[int, str] | None:
        if self.group_failed:
            return None
        return {pid: f"ticks:{pid}" for pid, (g, _c, _i) in self.procs.items() if g == pgid}

    def _signal(self, pid: int, _start: str, sig: int, **_kwargs: Any) -> bool:
        self.sent.append((pid, sig))
        if self.on_signal is not None:
            self.on_signal(pid, sig)
        if pid in self.procs and (sig == signal.SIGKILL or not self.procs[pid][2]):
            del self.procs[pid]
        return True


def test_a_proven_group_stays_ours_after_its_last_cookie_process_exits_on_term(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra B5, at a restart: the group is proven the attempt's by its cookie member 50; 50
    exits on the TERM while 51, a member without the cookie, ignores it. The proof holds while
    the group has members, so the KILL's reading still names 51 and KILLs it."""
    box = _Procs(monkeypatch, p50=(PGID, True, False), p51=(PGID, False, True))

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        await engine.stops.restart_ladder(RUN_ID, (PGID, "t"))
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    assert box.sent == [(50, signal.SIGTERM), (51, signal.SIGTERM), (51, signal.SIGKILL)]
    assert box.procs == {}


def test_a_group_proof_ends_at_the_first_empty_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra B4: a detached cookie process 60 keeps the attempt's reading nonempty after its
    group reads empty. The pgid is then reused by strangers (a new leader token, a member, no
    cookie): `left` names 60 only, and the restart's ladder signals no stranger."""
    box = _Procs(monkeypatch, p60=(60, True, True))

    async def scenario() -> list[Left]:
        engine = _engine(tmp_path)
        _adopt(engine)
        _prove(engine)
        looks = [engine.stops.left(PGID, "t", RUN_ID)]  # the group reads empty
        box.procs |= {PGID: (PGID, False, True), 99: (PGID, False, True)}  # strangers
        looks.append(engine.stops.left(PGID, "t", RUN_ID))
        await engine.stops.restart_ladder(RUN_ID, (PGID, "t"))
        await engine.shutdown()
        _close(engine)
        return looks

    looks = asyncio.run(scenario())
    assert [set(look.pids) for look in looks] == [{60}, {60}]
    assert {pid for pid, _sig in box.sent} == {60}


def test_a_ladder_that_cannot_confirm_its_kill_is_one_line_in_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A restart's ladder whose reading fails still signals what it names, and its failure is
    reported in one line; it never stops the engine (DL-576)."""
    box = _Procs(monkeypatch, p50=(PGID, True, False))
    box.group_failed = True

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        await engine.stops.restart_ladder(RUN_ID, (PGID, "t"))
        assert engine.failure.cause is None
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    assert box.sent[0] == (50, signal.SIGTERM)
    assert "j.1.1: what the engine that died left was not ended: KILL not confirmed" in (
        capfd.readouterr().err
    )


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

_LONG = EngineSettings(grace_term_s=1.0, grace_kill_s=1.0)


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
    assert slept == [runner_stops.LOST_LOOK_GAP_S] and looks == []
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


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("matches", [True, False], ids=["same-token", "reused-pid"])
def test_a_restart_ladder_without_the_cookie_obeys_the_leader_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, matches: bool
) -> None:
    """O, DL-444: with no cookie to read, a restart's ladder runs on the group only while its
    leader passes its start token, never on a reused pid."""
    sent: list[tuple[int, int]] = []
    alive = True
    monkeypatch.setattr(runner_stops, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(
        runner_procid, "verify_alive", lambda pid, token: alive and matches and token == "t"
    )

    def kill(group: int, sig: int) -> None:
        nonlocal alive
        sent.append((group, sig))
        if sig == signal.SIGKILL:
            alive = False

    monkeypatch.setattr(runner_procid, "killpg_quiet", kill)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        engine.adopt_attempt(AttemptFacts(RUN_ID, "j", 1, 1, tmp_path / "spool"))
        engine.stops.note_boot(SPAWN)
        await engine.stops.restart_ladder(RUN_ID, (PGID, "t"))
        assert sent == ([(PGID, signal.SIGTERM), (PGID, signal.SIGKILL)] if matches else [])
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())


def test_a_slow_scan_of_proc_is_logged_once_per_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow_reads, capsys: pytest.CaptureFixture[str]
) -> None:
    """DL-572: the engine's reads of `/proc` are timed where it calls them, one line for each
    scan and none for each pid."""
    _World(monkeypatch)

    async def scenario() -> None:
        engine = _engine(tmp_path)
        _adopt(engine)
        capsys.readouterr()
        engine.stops.scan()
        engine.stops.left(PGID, "t")
        engine.stops.left(PGID, "t", scan=_found())
        await engine.shutdown()
        _close(engine)

    asyncio.run(scenario())
    lines = [line for line in capsys.readouterr().err.splitlines() if "slow:" in line]
    assert lines == [
        "dsl41: WARNING: slow: scanning /proc for the processes of this run root took 10.0 s"
        " (over 3 s)",
        f"dsl41: WARNING: slow: scanning /proc for what is left of {RUN_ID} (group {PGID})"
        " took 10.0 s (over 3 s)",
        f"dsl41: WARNING: slow: scanning /proc for what is left of {RUN_ID} (group {PGID})"
        " took 10.0 s (over 3 s)",
    ]
