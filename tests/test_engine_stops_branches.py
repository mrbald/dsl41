"""The branches of the stop wiring that the scenarios of `test_engine_stops.py` do not take: the
adapter's observed launch, the stop ladder, the engine's side of the tiers, the restart's
observations and cleanups, and the reads that show an attempt (spec-wiring 2b, DL-426,
spec-restart). Real processes where a branch
needs one; a stand-in where the branch is about a race or a failure the host cannot produce on
demand."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dispatch_fixtures import dispatch_record
from store_surgery import rows

from dsl41 import runner_adapters, runner_procid, runner_stops
from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import (
    AdapterContext,
    FakeAdapter,
    FileWatcherAdapter,
    Launch,
    LocalCommandAdapter,
    spool_record,
    stop_ladder,
)
from dsl41.runner_clock import EngineError, RealClock, VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_control import attempt_note, status_label
from dsl41.runner_journal import decode_snapshot, open_reader
from dsl41.runner_startup import resume_run, start_run
from dsl41.display_time import format_local_at
from dsl41.runner_stops import STOP_IN_PROGRESS, AttemptFacts
from dsl41.runtime_policy import MAX_KILL_SIGNALS, RuntimePolicySettings

T0 = datetime(2026, 7, 1, 8, 0)
RUN_ID = "5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10"
OTHER_ID = "0f6a8f4c-1c2d-4b5e-8f90-a1b2c3d4e5f6"
_JIL = "insert_job: j\njob_type: c\ncommand: sleep 30\n"
#: when a stop began, and its local time as a status line shows it (DL-576)
_SINCE = "2026-07-01T08:00:05+00:00"
_SINCE_SHOWN = format_local_at(_SINCE)[11:]


class _Seen:
    """An `AttemptObserver` that keeps what it was told."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def spawn_recorded(self, spawn: Mapping[str, Any]) -> None:
        self.calls.append(("spawn", dict(spawn)))

    def status_recorded(self, status: Mapping[str, Any]) -> None:
        self.calls.append(("status", dict(status)))

    def spawn_failed(self, error: str) -> None:
        self.calls.append(("spawn_failed", error))

    def wrapper_exited(self, spawn: Mapping[str, Any] | None) -> None:
        self.calls.append(("exited", spawn))

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def _ctx(tmp_path: Path) -> AdapterContext:
    run_root = tmp_path / "root"
    return AdapterContext(
        clock=RealClock(),
        run_root=run_root,
        run_id=RUN_ID,
        spool=run_root / "runs" / "j.1" / "1",
    )


def _job(command: str = "sleep 30") -> Any:
    return lower_source(f"insert_job: j\njob_type: c\ncommand: {command}\n").jobs["j"]


# ------------------------------------------------------------------- the observed launch


def test_an_observed_launch_reports_spawn_then_record(tmp_path: Path) -> None:
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = Launch(seen, ctx.spool)
    asyncio.run(LocalCommandAdapter(grace_seconds=1.0).observe(_job("true"), 1, ctx, launch))
    assert seen.names() == ["spawn", "status"]
    assert seen.calls[1][1]["outcome"] == "exited" and launch.lifeline is None


def test_a_wrapper_that_cannot_start_is_a_failed_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_spawn(*_: Any, **__: Any) -> Any:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    seen = _Seen()
    ctx = _ctx(tmp_path)
    asyncio.run(LocalCommandAdapter().observe(_job(), 1, ctx, Launch(seen, ctx.spool)))
    assert seen.calls == [("spawn_failed", "wrapper spawn failed: [Errno 24] Too many open files")]


class _Transport:
    """The stand-in stdin's transport: `queued` bytes of the spec line not yet in the pipe."""

    def __init__(self, queued: int = 0) -> None:
        self.queued, self.aborted = queued, False

    def get_write_buffer_size(self) -> int:
        return self.queued

    def abort(self) -> None:
        self.aborted, self.queued = True, 0


class _Proc:
    """A wrapper stand-in: the spec's `drain` fails or cancels as told, with `queued` bytes of
    the line left in the transport; `kill`, `wait` and the close of `stdin` are recorded."""

    def __init__(self, fail: BaseException | None = None, queued: int = 0) -> None:
        self.killed = False
        self.returncode = 0
        fail_with = fail

        class _Stdin:
            closed = False
            transport = _Transport(queued)

            def write(self, *_: bytes) -> None: ...

            async def drain(self) -> None:
                if fail_with is not None:
                    raise fail_with

            def close(self) -> None:
                self.closed = True

        self.stdin = _Stdin()

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("fail", "queued", "expected"),
    [
        (
            BrokenPipeError(32, "Broken pipe"),
            0,
            [("spawn_failed", "wrapper spawn failed: [Errno 32] Broken pipe")],
        ),
        (asyncio.CancelledError(), 0, "cancelled"),
        (asyncio.CancelledError(), 4096, "cancelled"),
    ],
    ids=["spec_write_failed", "cancelled_with_the_line_delivered", "cancelled_with_bytes_queued"],
)
def test_a_wrapper_lost_while_its_spec_is_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail: BaseException,
    queued: int,
    expected: Any,
) -> None:
    """A cancel while the whole line is in the pipe closes the lifeline: the wrapper may hold
    the line, so it is never killed. A cancel while part of the line is still queued kills the
    wrapper, which cannot hold the newline, and drops the pipe (DL-359, DL-575)."""
    proc = _Proc(fail, queued)

    async def spawn(*_: Any, **__: Any) -> Any:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    seen = _Seen()
    ctx = _ctx(tmp_path)
    run = LocalCommandAdapter().observe(_job(), 1, ctx, Launch(seen, ctx.spool))
    if expected == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
        assert proc.killed is bool(queued) and seen.calls == []
        assert proc.stdin.closed is not bool(queued)
        assert proc.stdin.transport.aborted is bool(queued)
    else:
        asyncio.run(run)
        assert seen.calls == expected


def test_a_stop_before_the_wrapper_exists_kills_it_unlaunched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _Proc()
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = Launch(seen, ctx.spool)

    async def spawn(*_: Any, **__: Any) -> Any:
        launch.abort()  # the stop lands while the wrapper is being created
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(LocalCommandAdapter().observe(_job(), 1, ctx, launch))
    assert proc.killed and seen.calls == [("exited", None)]


class _StoppedAsTheSpecGoes(Launch):
    """A launch whose stop lands while the spec is written: `aborted` turns true as the
    adapter hands the line to the transport, before `spawn.json` exists."""

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "spec_written" and value:
            object.__setattr__(self, "aborted", True)
        object.__setattr__(self, name, value)


def test_a_stop_while_the_spec_is_on_its_way_closes_the_lifeline(tmp_path: Path) -> None:
    """A stop that lands during the spec write, before `spawn.json`: the lifeline is closed as
    soon as the spec is sent, so the wrapper starts no command or ends what it launched, and
    records it (DL-575)."""
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = _StoppedAsTheSpecGoes(seen, ctx.spool)
    asyncio.run(
        asyncio.wait_for(LocalCommandAdapter(grace_seconds=1.0).observe(_job(), 1, ctx, launch), 30)
    )
    status = [call for name, call in seen.calls if name == "status"]
    assert [s["cause"] for s in status] == ["parent lost"]


def test_launch_abort_branches(tmp_path: Path) -> None:
    """`abort` before a wrapper exists only marks it; with the whole spec line in the kernel it
    closes the pipe, `spawn.json` or not, and never kills; with part of the line still queued
    it kills the wrapper once (DL-359, DL-575, DL-576)."""
    launch = Launch(_Seen(), tmp_path)
    launch.abort()
    assert launch.aborted and launch.lifeline is None
    proc = _Proc()
    launch = Launch(_Seen(), tmp_path, proc=proc, spec_written=True, lifeline=proc.stdin)  # type: ignore[arg-type]
    (tmp_path / "spawn.json").write_text("{}")
    launch.abort()
    assert launch.lifeline is None and proc.stdin.closed and not proc.killed
    launch.release()
    assert not proc.killed
    # part of the line still queued, so the wrapper cannot hold its newline
    queued = _Proc(queued=4096)
    launch = Launch(_Seen(), tmp_path, proc=queued, spec_written=True, lifeline=queued.stdin)  # type: ignore[arg-type]
    assert not launch.spec_sent
    launch.abort()
    assert queued.killed and queued.stdin.transport.aborted and launch.lifeline is None
    queued.killed = False
    launch.abort()
    assert not queued.killed  # killed once
    gone = Launch(_Seen(), None, proc=_Proc(), spec_written=False)  # type: ignore[arg-type]

    class _Gone(_Proc):
        def kill(self) -> None:
            raise ProcessLookupError

    gone.proc = _Gone()  # type: ignore[assignment]
    gone.abort()  # a wrapper already gone is not an error
    unspooled = Launch(_Seen(), None, proc=_Proc(), spec_written=True)  # type: ignore[arg-type]
    unspooled.abort()


def test_spec_sent_latches_once_the_line_reached_the_kernel(tmp_path: Path) -> None:
    """DL-576: a line queued after the spec never makes `spec_sent` false again, so `release`
    closes the pipe of a wrapper whose command may run and never kills it."""
    proc = _Proc()
    launch = Launch(_Seen(), tmp_path, proc=proc, spec_written=True, lifeline=proc.stdin)  # type: ignore[arg-type]
    assert launch.spec_sent and launch.delivered
    proc.stdin.transport.queued = 30  # the kill line, not yet in the pipe
    assert launch.spec_sent
    assert not launch.release() and not proc.killed and proc.stdin.closed


def _sent_lines(proc: Any) -> list[bytes]:
    lines: list[bytes] = proc.stdin.lines
    return lines


class _Pipe(_Proc):
    """A wrapper stand-in whose stdin records each write, closes as told, and whose transport
    reports a closed pipe after a write when `gone_on_write` says so."""

    def __init__(self, queued: int = 0, *, gone: bool = False, gone_on_write: bool = False) -> None:
        super().__init__(queued=queued)
        self.returncode = None  # type: ignore[assignment]
        stdin = self.stdin
        stdin.lines = []  # type: ignore[attr-defined]
        stdin.transport.closing = gone  # type: ignore[attr-defined]
        stdin.transport.is_closing = lambda: stdin.transport.closing  # type: ignore[attr-defined]

        def write(data: bytes) -> None:
            stdin.lines.append(data)  # type: ignore[attr-defined]
            if gone_on_write:
                stdin.transport.closing = True  # type: ignore[attr-defined]

        stdin.write = write  # type: ignore[method-assign]


def _stops_for(launch: Launch, signals: tuple[int, ...] | None) -> tuple[Any, AttemptFacts]:
    """`EngineStops.stop` over one attempt's facts, with no engine around it."""
    facts = AttemptFacts(RUN_ID, "j", 1, 1, Path("/nonexistent"), launch=launch)
    facts.kill_signals = signals
    stops = runner_stops.EngineStops.__new__(runner_stops.EngineStops)
    stops.engine = SimpleNamespace(  # type: ignore[assignment]
        attempt_facts=lambda _attempt: facts,
        now_present=lambda remember=True: T0,
    )
    return stops, facts


@pytest.mark.parametrize(
    "case", ["before_wrapper", "line_queued", "delivered", "closed_pipe", "gone", "epipe", "long"]
)
def test_a_stop_writes_a_kill_line_only_once_the_spec_reached_the_kernel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """DL-576 rule 1: before the whole spec line reached the kernel any stop kills the wrapper
    (or, before it exists, marks the launch); after it a KILLJOB writes one `kill` line with
    its list and leaves the pipe open, and any other stop closes the pipe. A line that cannot
    be written (the wrapper gone, EPIPE, a line not smaller than PIPE_BUF) is one line in the
    log, and the pipe is closed; nothing raises."""
    proc = _Pipe(
        4096 if case == "line_queued" else 0, gone=case == "gone", gone_on_write=case == "epipe"
    )
    launch = Launch(_Seen(), tmp_path, proc=proc, spec_written=True, lifeline=proc.stdin)  # type: ignore[arg-type]
    if case == "before_wrapper":
        launch = Launch(_Seen(), tmp_path)
    signals: tuple[int, ...] | None = (2, 9)
    if case == "closed_pipe":
        signals = None
    if case == "long":
        signals = (2,) * 4000 + (9,)
    stops, facts = _stops_for(launch, signals)
    stops.stop(RUN_ID, "oracle_kill")
    err = capsys.readouterr().err
    assert facts.stop_began == T0.isoformat() and facts.kill_signals is None
    if case == "before_wrapper":
        assert launch.aborted and not launch.killed
    elif case == "line_queued":
        assert proc.killed and launch.lifeline is None and _sent_lines(proc) == []
    elif case == "delivered":
        assert _sent_lines(proc) == [b'{"kill":[2,9]}\n'] and facts.kill_line == (2, 9)
        assert launch.lifeline is proc.stdin and not proc.stdin.closed and not proc.killed
    elif case == "closed_pipe":
        assert _sent_lines(proc) == [] and proc.stdin.closed and not proc.killed
    else:
        why = {
            "gone": "the wrapper's pipe is closed",
            "epipe": "the write failed: the wrapper is gone",
            "long": "one write takes fewer than",
        }[case]
        assert "j.1.1: the kill line was not written: " in err and why in err
        assert facts.kill_line == () and not proc.killed and launch.lifeline is None


def test_the_longest_admitted_kill_list_is_written_whole_in_one_line(tmp_path: Path) -> None:
    """DL-576: a KILLJOB list holds at most 64 signals, so its `kill` line, with the widest
    signal number this host has, is one write under the POSIX minimum PIPE_BUF of 512 bytes and
    reaches the wrapper as selected."""
    widest = max(signal.valid_signals())
    signals = RuntimePolicySettings.model_validate(
        {"kill_signals": [widest] * (MAX_KILL_SIGNALS - 1) + [9]}
    ).kill_signals
    assert len(signals) == MAX_KILL_SIGNALS == 64
    proc = _Pipe()
    launch = Launch(_Seen(), tmp_path, proc=proc, spec_written=True, lifeline=proc.stdin)  # type: ignore[arg-type]
    stops, facts = _stops_for(launch, signals)
    stops.stop(RUN_ID, "oracle_kill")
    [line] = _sent_lines(proc)
    assert len(line) < 512 and json.loads(line) == {"kill": list(signals)}
    assert facts.kill_line == signals and not proc.stdin.closed


def test_a_closed_lifeline_ends_the_command_as_engine_death_does(tmp_path: Path) -> None:
    """DL-575: the wrapper's stdin is its lifeline. Closing it once `spawn.json` was seen ends
    the command with the EOF's stop sequence, and the record is `parent lost` with the
    command's end, as when the engine dies."""
    ctx = _ctx(tmp_path)

    class _ClosesAtSpawn(_Seen):
        def spawn_recorded(self, spawn: Mapping[str, Any]) -> None:
            super().spawn_recorded(spawn)
            launch.release()

    seen = _ClosesAtSpawn()
    launch = Launch(seen, ctx.spool)
    asyncio.run(
        asyncio.wait_for(LocalCommandAdapter(grace_seconds=5.0).observe(_job(), 1, ctx, launch), 30)
    )
    assert seen.names() == ["spawn", "status"]
    status = seen.calls[1][1]
    assert (status["outcome"], status["cause"]) == ("terminated", "parent lost")
    assert status["observed"] == {"outcome": "signaled", "signal": signal.SIGTERM}


def test_a_spool_record_naming_another_run_refuses(tmp_path: Path) -> None:
    (tmp_path / "spawn.json").write_text(json.dumps({"version": 1, "run_id": OTHER_ID}))
    with pytest.raises(EngineError, match="stranger's record .DL-118."):
        spool_record(tmp_path / "spawn.json", RUN_ID)
    assert spool_record(tmp_path / "status.json", RUN_ID) is None


def test_a_wrapper_that_leaves_no_record_is_reported_with_its_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper's spawn.json is read once more after it exits, before the missing record is
    reported; a cancel while it runs closes the lifeline and waits for it."""
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = Launch(seen, ctx.spool)
    real = runner_adapters.spool_record

    def late(path: Path, run_id: str) -> Any:
        if path.name == "status.json":
            return None  # as if the wrapper never wrote it
        # spawn.json is first seen only after the wrapper exited
        exited = launch.proc is not None and launch.proc.returncode is not None
        return real(path, run_id) if exited else None

    monkeypatch.setattr(runner_adapters, "spool_record", late)
    asyncio.run(
        asyncio.wait_for(
            LocalCommandAdapter(grace_seconds=1.0).observe(_job("true"), 1, ctx, launch), 30
        )
    )
    assert seen.names() == ["spawn", "exited"]
    assert seen.calls[1][1] is not None


def test_a_cancelled_watch_closes_the_lifeline_and_lets_the_wrapper_record(
    tmp_path: Path,
) -> None:
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = Launch(seen, ctx.spool)

    async def scenario() -> None:
        task = asyncio.ensure_future(
            LocalCommandAdapter(grace_seconds=0.5).observe(_job(), 1, ctx, launch)
        )
        while "spawn" not in seen.names():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert ctx.spool is not None
    status = spool_record(ctx.spool / "status.json", RUN_ID)
    assert status is not None and status["cause"] == "parent lost"


# ------------------------------------------------------------------- the stop ladder


def _group(command: list[str]) -> tuple[subprocess.Popen[bytes], str]:
    child = subprocess.Popen(command, process_group=0)
    token = None
    while token is None:
        token = runner_procid.proc_start_token(child.pid)
    return child, token


def test_the_ladder_terms_and_returns_when_the_group_goes() -> None:
    child, token = _group(["sleep", "30"])
    asyncio.run(stop_ladder(child.pid, token, 5.0))
    assert child.wait(5) == -signal.SIGTERM


def test_the_ladder_kills_a_group_that_ignores_term() -> None:
    child, token = _group(
        [
            sys.executable,
            "-c",
            "import signal,time;signal.signal(signal.SIGTERM, signal.SIG_IGN);print(1,flush=True);time.sleep(30)",
        ]
    )
    asyncio.run(asyncio.sleep(0.3))
    asyncio.run(stop_ladder(child.pid, token, 0.2))
    assert child.wait(5) == -signal.SIGKILL


def test_the_ladder_sends_nothing_to_a_group_whose_leader_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[int] = []
    monkeypatch.setattr(runner_procid, "killpg_quiet", lambda *args: sent.append(args[1]))
    monkeypatch.setattr(runner_procid, "verify_alive", lambda *_: False)
    asyncio.run(stop_ladder(1, "t", 0.1))
    assert sent == []
    answers = iter([True, False])  # alive at TERM, gone by the KILL after a zero grace
    monkeypatch.setattr(runner_procid, "verify_alive", lambda *_: next(answers))
    monkeypatch.setattr(runner_adapters, "group_exists", lambda _pgid: False)  # and so is the group
    asyncio.run(stop_ladder(1, "t", 0.0))
    assert sent == [signal.SIGTERM]
    # a leader gone while its group lives: the closing SIGKILL (Opus 3, DL-226)
    answers = iter([True, False, False])
    monkeypatch.setattr(runner_adapters, "group_exists", lambda _pgid: True)
    asyncio.run(stop_ladder(1, "t", 0.0))
    assert sent == [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL]


def test_the_cookie_ladder_names_each_kill_it_cannot_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """spec-restart §3, DL-576: a restart's ladder over the cookie's readings raises one
    OSError naming each process whose KILL it cannot confirm: a refused send whose identity
    read failed, a refused send to a process still there, and a reading that could not decide.
    A refused send to a process that is gone is confirmed. The caller makes it one log line."""
    reading = runner_procid.Left(
        "unknown", {41: "ticks:41", 42: "ticks:42", 43: "ticks:43"}, "scan failed: EIO"
    )

    def gone(pid: int, _start: str) -> bool:
        if pid == 41:
            raise OSError(errno.EIO, "Input/output error")
        return pid == 43

    monkeypatch.setattr(runner_procid, "signal_ours", lambda *_a, **_k: False)
    monkeypatch.setattr(runner_procid, "scanned_process_gone", gone)
    monkeypatch.setattr(runner_procid, "verify_alive", lambda *_: False)
    with pytest.raises(OSError) as raised:
        asyncio.run(stop_ladder(1, "t", 0.0, members=lambda: reading, term=False))
    assert str(raised.value) == (
        "KILL not confirmed: identity read failed: [Errno 5] Input/output error;"
        " KILL not sent to pid 42; scan failed: EIO"
    )


# ------------------------------------------------------------------- the engine's side


def _engine(tmp_path: Path, text: str = _JIL, **kwargs: Any) -> Engine:
    return start_run(
        lower_source(text),
        tmp_path / "run",
        clock=VirtualClock(start=T0),
        adapters={"CMD": FakeAdapter(default=None)},
        **kwargs,
    )


def _adopt(engine: Engine, job: str = "j", run: int = 1, attempt: str = RUN_ID) -> AttemptFacts:
    assert engine.journal is not None
    if (
        job in engine.oracle.catalog.jobs
        and engine.dispatches.get(job, {}).get("run_number") != run
    ):
        engine.journal.append(
            dispatch_record(
                job,
                run,
                attempt=attempt,
                spool="/nonexistent",
                started_at=T0,
                rev=1,
                first_dispatch_seq=engine.journal.next_seq(),
            )
        )
    facts = AttemptFacts(
        attempt,
        job,
        run,
        1,
        Path("/nonexistent"),
        exited=True,
        env=dict(engine.dispatches.get(job, {}).get("env", {"DSL41_SCHEDULED_AT": T0.isoformat()})),
    )
    engine.adopt_attempt(facts)
    return facts


def test_a_group_recorded_under_another_boot_is_dead(tmp_path: Path) -> None:
    async def scenario() -> None:
        engine = _engine(tmp_path)
        stops = engine.stops
        child, token = _group(["sleep", "30"])
        try:
            assert stops.left(child.pid, token).alive
            stops.note_boot(
                {"command_pgid": child.pid, "command_start_time": token, "boot_id": "x"}
            )
            assert not stops.left(child.pid, token).alive
            stops.note_boot({"command_pgid": "not an int"})
        finally:
            child.kill()
            child.wait()
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(scenario())


def test_attempt_view_and_plan_bookkeeping_branches(tmp_path: Path) -> None:
    """The view is shown only for the job's current run while its attempt is unsettled; a plan
    that is done settles its attempt; an attempt is forgotten once its plan is done and
    its wrapper has exited."""

    async def scenario() -> None:
        engine = _engine(tmp_path)
        assert engine.attempt_view("j") is None  # no attempt
        _adopt(engine)
        assert engine.attempt_view("j") is None  # no row yet
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        assert engine.attempt_view("j") is not None
        engine._step_done("no such plan")
        engine._forget_if_over("unknown attempt")
        engine.attempts.wrapper_exited(RUN_ID, None)  # unobservable: plan rerun, recorded
        # the rerun is dispatched at once (no other attempt of the job is unsettled), so the
        # plan is done and, its wrapper gone, the attempt is forgotten
        assert not engine.attempts.knows(RUN_ID)
        _adopt(engine, run=2, attempt=OTHER_ID)
        assert engine.attempt_view("j") is None  # another run than the row's
        assert engine._job_attempt["j"] == OTHER_ID
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(scenario())


def test_a_watcher_is_cancelled_at_the_drain_and_keeps_its_open_attempt(tmp_path: Path) -> None:
    """spec-wiring 2b: a file watcher has no attempt; the drain cancels its polling, writes no
    outcome, and the restart resumes it from `watch.jsonl`."""
    run_root = tmp_path / "run"
    text = f"insert_job: w\njob_type: f\nwatch_file: {tmp_path / 'never'}\nwatch_interval: 60\n"

    async def scenario() -> Engine:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=RealClock(),
            adapters={"FW": FileWatcherAdapter()},
            hold_open=True,
            settings=EngineSettings(grace_term_s=0.5, grace_kill_s=0.5),
        )
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "w"}))
        while not (run_root / "runs" / "w.1" / "watch.jsonl").exists():
            await asyncio.sleep(0.01)
        assert await engine.request_stop() == "STOPPED"
        await asyncio.wait_for(loop, 30)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(scenario())
    assert engine.leaving_record == "clean_shutdown"
    assert [b for _, k, b in rows(run_root) if k == "outcome"] == []
    store = open_reader(run_root)
    try:
        stored = store.latest_snapshot()
        assert stored is not None
        assert list(decode_snapshot(stored.seq, stored.data, where="t").open.attempts)
    finally:
        store.close()


# ------------------------------------------------------------------- the restart's catch-up


def _open(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _engine(tmp_path)
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(scenario())
    [dispatch] = [b for _, k, b in rows(run_root) if k == "dispatch"]
    Path(dispatch["spool"]).mkdir(parents=True)
    return run_root, dispatch


def _resume(run_root: Path) -> Engine:
    async def scenario() -> Engine:
        engine = await resume_run(
            lower_source(_JIL),
            run_root,
            clock=VirtualClock(start=T0 + timedelta(minutes=1)),
            adapters={"CMD": FakeAdapter(default=None)},
            settings=EngineSettings(grace_term_s=0.2, grace_kill_s=0.3),
        )
        await engine.run_until_quiescent(engine.clock.now())
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    return asyncio.run(scenario())


def _write(spool: Path, name: str, dispatch: dict[str, Any], **fields: Any) -> None:
    identity = {"version": 1, "run_id": dispatch["attempt"], "job": "j", "run_number": 1}
    (spool / name).write_text(json.dumps({**identity, **fields}))


def test_a_record_a_live_wrapper_writes_after_the_observation_is_read_by_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling R3 (spec-restart §4): a wrapper still alive in this boot is not awaited. The
    attempt ends `engine_death` at its observation and its command gets the ladder; the
    record the wrapper writes right after the observation is read by nobody (Astra round 1,
    N2: the test orders the record after the observation itself, no wall timer)."""
    from dsl41 import runner_startup

    run_root, dispatch = _open(tmp_path)
    spool = Path(dispatch["spool"])
    me = os.getpid()
    token = runner_procid.proc_start_token(me)
    child, child_token = _group(["sleep", "30"])
    try:
        _write(
            spool,
            "spawn.json",
            dispatch,
            wrapper_pid=me,
            wrapper_start_time=token,
            command_pid=child.pid,
            command_pgid=child.pid,
            command_start_time=child_token,
            boot_id=runner_procid.current_boot_id(),
        )
        real = runner_startup._observe

        def observe_then_record(*args: Any) -> None:
            real(*args)
            _write(spool, "status.json", dispatch, outcome="exited", exit_code=0)

        monkeypatch.setattr(runner_startup, "_observe", observe_then_record)
        _resume(run_root)
        assert child.wait(5) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    [ended] = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert (ended["outcome"], ended["cause"]) == ("unobservable", "engine_death")


def test_a_live_wrapper_that_never_records_gets_the_ladder(tmp_path: Path) -> None:
    """spec-restart §4: an attempt whose wrapper lives and left no record ended with the
    engine; its command gets the cleanup's ladder at once, with no window."""
    run_root, dispatch = _open(tmp_path)
    spool = Path(dispatch["spool"])
    me = os.getpid()
    child, child_token = _group(["sleep", "30"])
    try:
        _write(
            spool,
            "spawn.json",
            dispatch,
            wrapper_pid=me,
            wrapper_start_time=runner_procid.proc_start_token(me),
            command_pid=child.pid,
            command_pgid=child.pid,
            command_start_time=child_token,
            boot_id=runner_procid.current_boot_id(),
        )
        _resume(run_root)
        assert child.wait(5) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    [ended] = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert (ended["outcome"], ended["cause"]) == ("unobservable", "engine_death")


def test_a_record_that_names_another_run_tuple_is_read_as_absent(tmp_path: Path) -> None:
    run_root, dispatch = _open(tmp_path)
    spool = Path(dispatch["spool"])
    _write(spool, "status.json", dispatch, job="k", outcome="exited", exit_code=0)
    _write(spool, "spawn.json", dispatch, wrapper_pid="x", boot_id="another boot")
    _resume(run_root)
    [ended] = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert ended["outcome"] == "unobservable"


def test_the_evidence_folds_from_the_snapshot_and_the_tail(tmp_path: Path) -> None:
    """spec-crash: a held job's evidence is shown until its next start, across a restart: from
    the snapshot, then the hold plans and the starts after it."""
    from dsl41.runner_startup import _fold_evidence
    from dsl41.runner_store import Record

    engine = Engine(lower_source(_JIL), clock=VirtualClock(start=T0), adapters={})
    snapshot = type("S", (), {"evidence": {"j": {"run_number": 1, "attempt": "j.1.1"}}})()

    def record(kind: str, **body: Any) -> tuple[int, Record]:
        return 0, Record(T0, kind, None, None, body)

    tail = [
        record("dispatch", job="j", run_number=1),
        record("follow_up", event="plan", job="k", run_number=3, evidence={"attempt": "k.3.1"}),
        record("dispatch", job="j", run_number=2),
        record("dispatch", job="x", run_number=1),
    ]
    _fold_evidence(engine, snapshot, tail)
    assert engine.evidence == {"k": {"attempt": "k.3.1", "run_number": 3}}
    _fold_evidence(engine, None, [])
    assert "k" in engine.evidence


def test_a_dispatch_record_carries_the_cause_it_follows() -> None:
    record = dispatch_record(
        "j", 1, attempt=RUN_ID, spool=None, started_at=T0, rev=1, after="engine_stop"
    )
    assert record.payload["after"] == "engine_stop"


# ------------------------------------------------------------------- the reads


@pytest.mark.parametrize(
    ("attempt", "note", "label"),
    [
        (None, "", "RUNNING"),
        ({"n": 1, "state": "RUNNING", "after": None}, "", "RUNNING"),
        (
            {"n": 2, "state": "RUNNING", "after": "update_stop"},
            "attempt 2, after update_stop",
            "RUNNING (attempt 2, after update_stop)",
        ),
        (
            {"n": 1, "state": "SPAWNING", "after": "lifeline"},
            "after lifeline",
            "RUNNING (after lifeline)",
        ),
        (
            {"n": 1, "state": "STOPPING", "cause": "oracle_kill", "since": _SINCE},
            f"STOPPING {_SINCE_SHOWN} (oracle_kill)",
            f"STOPPING {_SINCE_SHOWN} (oracle_kill)",
        ),
        (
            {"n": 1, "state": "STOPPING", "cause": "engine_stop", "note": None},
            "STOPPING (engine_stop)",
            "STOPPING (engine_stop)",
        ),
        ({"n": 1, "state": "STOPPING"}, "STOPPING", "STOPPING"),
        (
            {"n": 1, "state": "STOPPING", "note": STOP_IN_PROGRESS, "held": True},
            f"held: {STOP_IN_PROGRESS}",
            f"RUNNING (held: {STOP_IN_PROGRESS})",
        ),
        (
            {"state": "STOPPING", "note": STOP_IN_PROGRESS, "held": True, "since": _SINCE},
            f"held: {STOP_IN_PROGRESS} since {_SINCE_SHOWN}",
            f"RUNNING (held: {STOP_IN_PROGRESS} since {_SINCE_SHOWN})",
        ),
    ],
)
def test_the_attempt_is_shown_beside_the_status(attempt: Any, note: str, label: str) -> None:
    row: dict[str, Any] = {"status": "RUNNING"}
    if attempt is not None:
        row["attempt"] = attempt
    assert (attempt_note(row), status_label(row)) == (note, label)


# ------------------------------------------------------------------- the remaining arcs


def test_a_wrapper_that_exits_with_neither_record_is_reported_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrapper that exits before `spawn.json` and writes no record: `wrapper_exited` with no
    spawn, whose verdict is `wrapper_gone`."""
    stand_in = tmp_path / "wrapper.py"
    stand_in.write_text("import sys\nsys.stdin.readline()\nsys.exit(3)\n")  # the spec line
    monkeypatch.setattr(runner_adapters, "_WRAPPER_PATH", stand_in)
    seen = _Seen()
    ctx = _ctx(tmp_path)
    asyncio.run(LocalCommandAdapter().observe(_job(), 1, ctx, Launch(seen, ctx.spool)))
    assert seen.calls == [("exited", None)]


def test_engine_side_arcs(tmp_path: Path) -> None:
    """An observed attempt the oracle stops after it ended gets no second stop; a held job's
    evidence leaves at its next start; a wrapper reported gone with its spawn; a failed spawn
    named by its cause; `status` shows the evidence."""
    from dsl41.runner import _LiveRun, outcome_kind
    from dsl41.runner_control import ControlServer
    from dsl41.runner_stops import Observer

    async def scenario() -> None:
        engine = _engine(tmp_path)
        engine.evidence["j"] = {"run_number": 0, "attempt": "j.0.1"}
        server = ControlServer(engine, tmp_path / "unused.sock")
        assert server._status({"job": "j"})["jobs"]["j"]["interrupted"]["attempt"] == "j.0.1"
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        assert "j" not in engine.evidence  # run 1 started
        facts = _adopt(engine, attempt=OTHER_ID)
        facts.spool = tmp_path / "empty"
        facts.spool.mkdir()
        spawn = {"command_pgid": 2**22 + 7, "command_pid": 2**22 + 7, "command_start_time": "t"}
        Observer(engine.stops, OTHER_ID).wrapper_exited(spawn)
        third = "9d1f2e3c-4b5a-4c6d-8e7f-0a1b2c3d4e5f"
        engine.adopt_attempt(
            AttemptFacts(third, "j", 1, 1, facts.spool, env={"DSL41_SCHEDULED_AT": T0.isoformat()})
        )
        Observer(engine.stops, third).wrapper_exited(None)  # no spawn.json: nothing to note
        assert engine.attempts.state(third) == "ENDED"
        assert (
            engine.attempts.knows(OTHER_ID) is False or engine.attempts.state(OTHER_ID) == "ENDED"
        )
        # its wrapper still runs (`exited` false), so the ended attempt is not yet forgotten
        engine.adopt_attempt(
            AttemptFacts(RUN_ID, "j", 1, 1, facts.spool, env={"DSL41_SCHEDULED_AT": T0.isoformat()})
        )
        engine.attempts.wrapper_exited(RUN_ID, None)
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        ended = _LiveRun(1, asyncio.ensure_future(done), attempt=RUN_ID)  # type: ignore[arg-type]
        engine._kill(ended)  # ended already: reaped, never stopped again
        assert ended.task in engine._reaping
        assert (
            outcome_kind(runner_adapters.Failed("wrapper spawn failed: EMFILE")) == "spawn_failed"
        )
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(scenario())


# ------------------------------------------------------------------- rework round 2


def test_the_ladder_kills_members_that_outlive_their_leader() -> None:
    """Opus 3 (DL-226), for a restart's ladder off the cookie: under dash `sh` leads the group,
    and a child that ignores TERM outlives it. The ladder sends the closing SIGKILL once the
    leader is gone while the group still exists."""
    script = "(trap '' TERM; exec sleep 30) & wait"
    child, token = _group(["/bin/sh", "-c", script])

    async def scenario() -> None:
        await asyncio.sleep(0.3)  # the member has trapped TERM
        await stop_ladder(child.pid, token, 2.0)
        child.wait(5)
        for _ in range(100):
            if not runner_adapters.group_exists(child.pid):
                break
            await asyncio.sleep(0.05)

    try:
        asyncio.run(scenario())
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
    assert child.returncode == -signal.SIGTERM
    assert not runner_adapters.group_exists(child.pid)  # the member died of the closing SIGKILL


def test_a_dead_unreaped_leader_is_no_live_member() -> None:
    """A group whose only member is a zombie its parent has not reaped holds no live member,
    so a stop it took is not reported as survived."""
    child, _token = _group(["sleep", "30"])
    try:
        assert runner_procid.group_may_have_live_member(child.pid)
        os.kill(child.pid, signal.SIGKILL)
        for _ in range(100):
            if not runner_procid.group_may_have_live_member(child.pid):
                break
            time.sleep(0.05)
        assert not runner_procid.group_may_have_live_member(child.pid)
    finally:
        child.kill()
        child.wait()


def test_the_oracle_takes_hold_only_on_a_failure() -> None:
    """The interruption hold rides only on a FAILURE (DL-424): any other use is refused."""
    from dsl41.oracle import Oracle
    from dsl41.oracle_state import OracleError

    oracle = Oracle(lower_source(_JIL))
    oracle.feed(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}))
    bad = Event(at=T0, kind="STATUS", payload={"job": "j", "status": "RUNNING", "hold": True})
    with pytest.raises(OracleError, match="only on a FAILURE"):
        oracle.feed(bad)


def test_a_stop_still_queued_at_teardown_is_answered() -> None:
    async def scenario() -> str:
        engine = Engine(lower_source(_JIL), clock=VirtualClock(start=T0), adapters={})
        reply = engine.request_stop()
        await engine.shutdown()  # the loop never ran
        return await reply

    assert asyncio.run(scenario()) == "STARTING"


def test_a_starting_engine_waits_out_a_probe_and_refuses_a_holder(tmp_path: Path) -> None:
    """Astra M5: `engine stop --wait` probes `leader.lock` with a shared flock for microseconds;
    an engine starting meanwhile retries for one second before it refuses. A real holder is
    still refused, named."""
    import fcntl
    import threading

    from dsl41.runner_ledger import ACQUIRE_PATIENCE_S, acquire_run_root

    run_root = tmp_path / "root"
    run_root.mkdir()
    probe = os.open(run_root / "leader.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(probe, fcntl.LOCK_SH)
    threading.Timer(0.3, os.close, (probe,)).start()  # held across the acquisition's first try
    acquire_run_root(run_root).release()
    holder = acquire_run_root(run_root)
    try:
        started = time.monotonic()
        with pytest.raises(EngineError, match="held by another engine"):
            acquire_run_root(run_root)
        assert time.monotonic() - started >= ACQUIRE_PATIENCE_S
    finally:
        holder.release()


def test_a_restart_keeps_each_plan_step_s_time_monotone(tmp_path: Path) -> None:
    """Astra M1, as Opus R2-1 corrected it: a recovered step is stamped with the attempt's
    recorded end, never earlier than the admission frontier; an attempt with no recorded end
    (here the marked job's hold) takes the frontier. A wrapper that ended later than the
    journal's last instant cannot make the hold go back in time."""
    text = _JIL + "\ninsert_job: k\njob_type: c\ncommand: sleep 30\n"
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
            non_idempotent={"k": "posts twice"},
        )
        for job in ("j", "k"):
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(first())
    [j_dispatch] = [b for _, k, b in rows(run_root) if k == "dispatch" and b["job"] == "j"]
    spool = Path(j_dispatch["spool"])
    spool.mkdir(parents=True)
    late = (T0 + timedelta(seconds=30)).isoformat() + "+00:00"
    _write(spool, "status.json", j_dispatch, outcome="exited", exit_code=0, ended_at=late)

    async def restart() -> Engine:
        engine = await resume_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0 + timedelta(minutes=1)),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await engine.run_until_quiescent(engine.clock.now())
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(restart())
    assert engine.oracle.store.job["j"].status == "SUCCESS"
    k = engine.oracle.store.job["k"]
    assert (k.status, k.on_hold) == ("FAILURE", True)
    fed = [b for _, kind, b in rows(run_root) if kind == "input" and b.get("source") == "reconcile"]
    stamps = {b["payload"]["job"]: b["at"] for b in fed}
    assert stamps == {"k": T0.isoformat(), "j": (T0 + timedelta(seconds=30)).isoformat()}


def test_a_replacement_dispatch_carries_its_cause_on_the_wire() -> None:
    """Astra N3: the wire's `dispatch` projects `after`, the cause of the stop the replacement
    follows; a first attempt's has none."""
    from dsl41.runner_journal import wire_record

    first = dispatch_record("j", 1, attempt=RUN_ID, spool=None, started_at=T0, rev=1)
    second = dispatch_record(
        "j", 1, attempt=OTHER_ID, spool=None, started_at=T0, rev=1, ordinal=2, after="engine_stop"
    )
    assert "after" not in (wire_record(first) or {})
    assert (wire_record(second) or {})["after"] == "engine_stop"


def test_a_long_note_is_cut_to_the_attempt_column() -> None:
    """Opus 6: a ladder's exception text has no bound of its own; the note is cut to the
    column the TUI keeps for it, and `query --brief` widens its status field to fit."""
    from dsl41.runner_control import ATTEMPT_NOTE_WIDTH

    row = {"status": "RUNNING", "attempt": {"n": 1, "state": "STOPPING", "note": "x" * 200}}
    note = attempt_note(row)
    assert len(note) == ATTEMPT_NOTE_WIDTH and note.endswith("…")
    assert status_label(row) == note


def test_a_success_recorded_before_an_outage_deadline_stands(tmp_path: Path) -> None:
    """Opus R2-1: `x` exits 0 at T0+2m, its `term_run_time` (10 minutes) falls inside the
    outage, and the engine restarts at T0+30m. The completion is fed at its recorded end, so
    it beats the deadline: `x` ends SUCCESS and `y`, on `s(x)`, runs."""
    text = (
        "insert_job: x\njob_type: c\ncommand: x\nterm_run_time: 10\n\n"
        "insert_job: y\njob_type: c\ncommand: y\ncondition: s(x)\n"
    )
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "x"}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(first())
    [dispatch] = [b for _, k, b in rows(run_root) if k == "dispatch"]
    spool = Path(dispatch["spool"])
    spool.mkdir(parents=True)
    ended = (T0 + timedelta(minutes=2)).isoformat() + "+00:00"
    identity = {"version": 1, "run_id": dispatch["attempt"], "job": "x", "run_number": 1}
    (spool / "status.json").write_text(
        json.dumps({**identity, "outcome": "exited", "exit_code": 0, "ended_at": ended})
    )

    async def restart() -> Engine:
        engine = await resume_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0 + timedelta(minutes=30)),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await engine.run_until_quiescent(T0 + timedelta(minutes=31))
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(restart())
    assert engine.oracle.store.job["x"].status == "SUCCESS"
    assert engine.oracle.store.job["y"].run_number == 1
    assert [b["job"] for _, k, b in rows(run_root) if k == "dispatch"] == ["x", "y"]


def test_a_store_of_another_state_version_refuses_by_name(tmp_path: Path) -> None:
    """Opus R2-2: the plan-step grammar changed with 25, so a store written by a 24 binary,
    whose open plan may hold the older two-step hold, refuses to start naming both versions."""
    import sqlite3
    from contextlib import closing

    from dsl41.runner_ledger import STATE_MACHINE_VERSION

    run_root, _dispatch = _open(tmp_path)
    with closing(sqlite3.connect(run_root / "engine.db", isolation_level=None)) as db:
        db.execute("UPDATE meta SET value = '24' WHERE key = 'state_version'")
    assert STATE_MACHINE_VERSION == 29
    with pytest.raises(EngineError, match="state version 24, this binary runs 29"):
        _resume(run_root)


def test_a_live_plan_cut_before_its_feed_is_stamped_at_the_recorded_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra M1 reopened: a plan committed live carries no end; the restart reads it from the
    attempt's `outcome` record. `x` started at T0 with a one-minute deadline, its wrapper
    recorded exit 0 at T0+2m, and the engine died after the outcome and plan commit, before
    the feed. The restart feeds it at T0+2m, so the deadline fires first: `x` is TERMINATED,
    the completion is rejected stale, and `y` (`s(x)`) never starts."""
    text = (
        "insert_job: x\njob_type: c\ncommand: x\nterm_run_time: 1\n\n"
        "insert_job: y\njob_type: c\ncommand: y\ncondition: s(x)\n"
    )
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "x"}))
        await engine.run_until_quiescent(T0)
        [dispatch] = [b for _, k, b in rows(run_root) if k == "dispatch"]
        run_id = dispatch["attempt"]
        engine.adopt_attempt(
            AttemptFacts(
                run_id,
                "x",
                1,
                1,
                Path(dispatch["spool"]),
                env={"DSL41_SCHEDULED_AT": T0.isoformat()},
            )
        )
        monkeypatch.setattr(engine, "perform_plan", lambda _attempt: None)  # dies before it
        ended = (T0 + timedelta(minutes=2)).isoformat() + "+00:00"
        record = {"version": 1, "run_id": run_id, "job": "x", "run_number": 1}
        engine.attempts.spawn_recorded(run_id, {**record, "started_at": T0.isoformat()})
        engine.attempts.status_recorded(
            run_id, {**record, "outcome": "exited", "exit_code": 0, "ended_at": ended}
        )
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(first())
    [plan] = [b for _, k, b in rows(run_root) if k == "follow_up" and b["event"] == "plan"]
    assert "ended_at" not in plan["steps"][0]["payload"]  # the outcome says it, not the plan

    async def restart() -> Engine:
        engine = await resume_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0 + timedelta(minutes=5)),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await engine.run_until_quiescent(T0 + timedelta(minutes=6))
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(restart())
    assert engine.oracle.store.job["x"].status == "TERMINATED"
    assert engine.oracle.store.job.get("y") is None or engine.oracle.store.job["y"].run_number == 0
    decisions = [b for _, k, b in rows(run_root) if k == "decision"]
    assert [b["code"] for b in decisions if b["decision"] == "rejected"] == ["stale_completion"]
    [feed] = [b for _, k, b in rows(run_root) if k == "input" and b.get("source") == "reconcile"]
    assert feed["at"] == (T0 + timedelta(minutes=2)).isoformat()


def test_a_record_written_before_the_observation_ends_the_attempt_natural(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R2-M1's case without the window: the wrapper wrote exit 0 as the engine died. The
    restart reads the spool once, at the attempt's observation in the loop, after the fold,
    so the record written meanwhile ends the attempt `natural` and it completes; nothing is
    rerun (spec-restart §4)."""
    from dsl41 import runner_startup

    run_root, dispatch = _open(tmp_path)
    spool = Path(dispatch["spool"])
    _write(spool, "spawn.json", dispatch, wrapper_pid=1, wrapper_start_time="t", boot_id="b")
    real = runner_startup._first_reading

    def records_after_the_fold(engine: Any, tail: Any, stopping: Any) -> Any:
        _write(spool, "status.json", dispatch, outcome="exited", exit_code=0)
        return real(engine, tail, stopping)

    monkeypatch.setattr(runner_startup, "_first_reading", records_after_the_fold)
    _resume(run_root)
    [ended] = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert ended["outcome"] == "natural"
    assert [
        b["plan"] for _, k, b in rows(run_root) if k == "follow_up" and b["event"] == "plan"
    ] == ["complete"]


def test_a_cancel_while_the_wrapper_is_created_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel inside the wrapper's creation, where asyncio ends what it started: the launch
    has no process, so `release` has nothing to stop and nothing is reported (DL-359)."""
    entered = asyncio.Event()

    async def held(*_: Any, **__: Any) -> Any:
        entered.set()
        await asyncio.get_running_loop().create_future()  # only a cancel ends it

    monkeypatch.setattr(asyncio, "create_subprocess_exec", held)
    seen = _Seen()
    ctx = _ctx(tmp_path)
    launch = Launch(seen, ctx.spool)

    async def scenario() -> None:
        task = asyncio.create_task(LocalCommandAdapter().observe(_job(), 1, ctx, launch))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert launch.proc is None and not launch.killed and seen.calls == []
