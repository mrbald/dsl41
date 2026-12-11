"""`dsl41 run` ends in two parts (DL-581). The settle shuts down what the run started and decides
the exit code once, from the gravest fault seen. The leave ignores TERM, INT and HUP, gives back
what the run held, each step alone, and writes the last line; nothing there changes the code.

Faults are injected. A process test stops at a barrier the leave reaches, never at a timer."""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from dsl41 import cli_run, runner_startup
from dsl41.cli import app
from dsl41.ir import lower_source
from dsl41.runner import Engine
from dsl41.runner_admission import Attempt, TimeHalfStop
from dsl41.runner_clock import EngineError
from dsl41.runner_config import runtime_profile_from_cli
from dsl41.runner_control import ControlServer
from dsl41.runner_journal import Journal, ReplayFault, read_records
from dsl41.runner_ledger import LeaderLock, acquire_run_root
from dsl41.runner_store import SqliteStore
from dsl41.state_machine import STATECHART_LOG_PREFIX, UnhandledEvent
from dsl41.status_hook import HookSettings

_JIL = "insert_job: j\njob_type: c\ncommand: x\nmachine: localhost\n"
TIMEOUT_S = 60.0


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    run_root: Path,
    *,
    stop: bool = True,
    before_stop: Callable[[], None] | None = None,
    **kwargs: Any,
) -> int:
    """`dsl41 run` in-process on a one-job estate. With `stop`, a SIGTERM drains the engine
    once it is up, as the unit's stop does; `before_stop` runs just before it."""
    real = cli_run._await_started
    up: list[asyncio.Event] = []

    async def started(engine: Engine, loop_task: Any) -> bool:
        answer = await real(engine, loop_task)
        up[0].set()
        return answer

    monkeypatch.setattr(cli_run, "_await_started", started)

    async def scenario() -> int:
        up.append(asyncio.Event())
        serve = asyncio.ensure_future(
            cli_run._serve_run(
                lower_source(_JIL),
                run_root,
                False,
                [],
                profile=runtime_profile_from_cli(),
                **kwargs,
            )
        )
        if stop:
            waiting = asyncio.ensure_future(up[0].wait())
            async with asyncio.timeout(TIMEOUT_S):
                await asyncio.wait({serve, waiting}, return_when=asyncio.FIRST_COMPLETED)
            waiting.cancel()
            assert not serve.done(), serve.result()
            if before_stop is not None:
                before_stop()
            signal.raise_signal(signal.SIGTERM)
        async with asyncio.timeout(TIMEOUT_S):
            return await serve

    return asyncio.run(scenario())


def _fails(decided: int) -> Exception:
    """The fault that decides `decided` when the loop's first choice raises it."""
    if decided == 7:
        return UnhandledEvent("test: a chart met a gap")
    attempt = Attempt(index=3, at=datetime(2026, 7, 1), request_id="engine:3", fingerprint="f")
    return TimeHalfStop(attempt, RuntimeError("test: a timer fault"))


def _decide(monkeypatch: pytest.MonkeyPatch, decided: int) -> None:
    raised = _fails(decided)

    def next_work(self: Engine, *args: Any) -> Any:
        raise raised

    monkeypatch.setattr(Engine, "_next_work", next_work)


def _fail_late(monkeypatch: pytest.MonkeyPatch, step: str) -> str:
    """Make a step of the leave fail after it did its work; answer the one line it earns."""
    if step == "store_close":
        detach = Journal.detach

        def failing_detach(self: Journal) -> None:
            detach(self)
            raise OSError("test: the close failed")

        monkeypatch.setattr(Journal, "detach", failing_detach)
        return "dsl41: the store's close failed: OSError('test: the close failed')"
    release = LeaderLock.release

    def failing_release(self: LeaderLock) -> None:
        release(self)
        raise OSError("test: the unlock failed")

    monkeypatch.setattr(LeaderLock, "release", failing_release)
    return "dsl41: the run root's lock release failed: OSError('test: the unlock failed')"


def _events(run_root: Path) -> list[str]:
    return [
        r.payload["event"] for _, r in read_records(run_root / "engine.db") if r.kind == "engine"
    ]


@pytest.mark.parametrize("decided", [7, 6], ids=["statechart_error", "time_half_stop"])
@pytest.mark.parametrize("step", ["store_close", "unlock"])
def test_a_late_failure_keeps_a_decided_code(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    decided: int,
    step: str,
) -> None:
    """BUG-124: the engine decided 7 or 6, then the store's close or the lock's release raises.
    The code stands, the unit's `RestartPreventExitStatus=2 6 7` holds it down, and the failure
    is one line. The lock is free for the operator's retry."""
    _decide(monkeypatch, decided)
    line = _fail_late(monkeypatch, step)
    assert _serve(monkeypatch, short_root / "root", stop=False) == decided
    assert capsys.readouterr().err.splitlines().count(line) == 1
    monkeypatch.undo()
    acquire_run_root(short_root / "root").release()


class _Broken:
    """A standard error whose every write fails, as a closed pipe's does; it keeps what it
    was given."""

    def __init__(self) -> None:
        self.tried: list[str] = []

    def write(self, text: str) -> int:
        self.tried.append(text)
        raise BrokenPipeError("test: stderr is closed")

    def flush(self) -> None:
        raise BrokenPipeError("test: stderr is closed")


def test_a_broken_stderr_drops_the_lifecycle_lines_and_keeps_the_code(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The running and stop lines are written where stderr is broken; a clean drain still exits
    0, with its last line as before (DL-602)."""
    broken = _Broken()
    monkeypatch.setattr(sys, "stderr", broken)
    assert _serve(monkeypatch, short_root / "root") == 0
    tried = [text for text in broken.tried if text.startswith("dsl41: ")]
    assert [text.split(":")[1] for text in tried] == [" engine running", " stop requested"]
    assert capsys.readouterr().out.splitlines()[-1] == "engine stopped: clean_shutdown"
    assert _events(short_root / "root")[-2:] == ["clean_shutdown", "snapshot"]


@pytest.mark.parametrize("step", ["store_close", "unlock"])
def test_a_failed_close_after_a_clean_stop_exits_0_with_one_line(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    """Every commit is durable before the leave, so a close that fails after a clean drain is
    reported and the code stays 0."""
    line = _fail_late(monkeypatch, step)
    assert _serve(monkeypatch, short_root / "root") == 0
    out, err = capsys.readouterr()
    assert err.splitlines().count(line) == 1
    assert out.splitlines()[-1] == "engine stopped: clean_shutdown"
    assert _events(short_root / "root")[-2:] == ["clean_shutdown", "snapshot"]


@pytest.mark.parametrize(
    ("decided", "code"), [(0, 7), (6, 6), (7, 7)], ids=["clean", "time_half_stop", "statechart"]
)
def test_a_statechart_error_met_while_the_server_closes_counts(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    decided: int,
    code: int,
) -> None:
    """A subscriber's chart fault as the server closes is a fault of the settle: it turns a
    clean 0 into 7, keeps an established 6 with a line that says so, and adds nothing to a 7."""
    real_close = ControlServer.close

    async def close(self: ControlServer) -> None:
        self.stop_on(UnhandledEvent("test: a late gap"))
        await real_close(self)

    monkeypatch.setattr(ControlServer, "close", close)
    if decided:
        _decide(monkeypatch, decided)
    assert _serve(monkeypatch, short_root / "root", stop=not decided) == code
    err = capsys.readouterr().err.splitlines()
    late = f"{STATECHART_LOG_PREFIX}: test: a late gap"
    already = f"{STATECHART_LOG_PREFIX}: the engine had already stopped with exit 6"
    assert (late in err, already in err) == (decided != 7, decided == 6)


@pytest.mark.parametrize("write", ["shutdown_record", "snapshot"])
def test_a_failed_shutdown_write_after_a_clean_drain_is_not_0(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    write: str,
) -> None:
    """The lifecycle's shutdown record and the snapshot that covers it are written in the loop;
    a full disk at either fails the engine, so the drain does not exit 0."""
    hit: list[str] = []
    real_append = SqliteStore.append

    def append(store: SqliteStore, *records: Any, **rows: Any) -> int:
        if any(r.kind == "engine" and r.payload.get("event") == "clean_shutdown" for r in records):
            hit.append("shutdown_record")
            raise sqlite3.OperationalError("database or disk is full")
        return real_append(store, *records, **rows)

    def put_snapshot(store: SqliteStore, *args: Any) -> Any:
        hit.append("snapshot")
        raise sqlite3.OperationalError("database or disk is full")

    def arm() -> None:
        if write == "shutdown_record":
            monkeypatch.setattr(SqliteStore, "append", append)
        else:
            monkeypatch.setattr(SqliteStore, "put_snapshot", put_snapshot)

    assert _serve(monkeypatch, short_root / "root", before_stop=arm) == 1
    assert hit == [write]
    assert "engine failed: database or disk is full" in capsys.readouterr().err.splitlines()


@pytest.mark.parametrize("step", ["server", "engine"])
def test_a_fault_in_the_settle_turns_a_clean_0_into_1(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    """The server's close or the engine's shutdown raises after a clean drain: the fault was met
    before the code was decided, so it counts, once, and the next step still runs."""
    torn: list[str] = []
    real_close, real_shutdown = ControlServer.close, Engine.shutdown

    async def close(self: ControlServer) -> None:
        await real_close(self)
        torn.append("server")
        if step == "server":
            raise RuntimeError("test: the server's close failed")

    async def shutdown(self: Engine) -> None:
        await real_shutdown(self)
        torn.append("engine")
        if step == "engine":
            raise RuntimeError("test: the engine's shutdown failed")

    monkeypatch.setattr(ControlServer, "close", close)
    monkeypatch.setattr(Engine, "shutdown", shutdown)
    assert _serve(monkeypatch, short_root / "root") == 1
    assert torn == ["server", "engine"]
    err = capsys.readouterr().err.splitlines()
    assert (
        f"engine failed: test: the {step}'s {'close' if step == 'server' else 'shutdown'} failed"
        in err
    )


def test_a_refusal_before_the_lock_keeps_its_code(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An access map that does not load refuses before the root is claimed: exit 2, and no
    lock file."""
    missing = short_root / "missing.toml"
    assert _serve(monkeypatch, short_root / "root", stop=False, access_map=missing) == 2
    assert str(missing) in capsys.readouterr().err
    assert not (short_root / "root" / "leader.lock").exists()


def test_a_failed_replay_keeps_its_code(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The restart's replay fails: the refusal is 2, and the lock is given back."""
    root = short_root / "root"
    assert _serve(monkeypatch, root) == 0
    attempt = Attempt(index=3, at=datetime(2026, 7, 1), request_id="engine:3", fingerprint="f")

    async def replay_fails(*args: Any, **kwargs: Any) -> Engine:
        raise ReplayFault(attempt, EngineError("test: diverged"))

    monkeypatch.setattr(runner_startup, "resume_run", replay_fails)
    capsys.readouterr()
    code = asyncio.run(
        cli_run._serve_run(lower_source(_JIL), root, True, [], profile=runtime_profile_from_cli())
    )
    assert code == 2
    assert "test: diverged" in capsys.readouterr().err
    acquire_run_root(root).release()


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (typer.Exit(2), 2),
        (EngineError("test: a refusal"), 2),
        (UnhandledEvent("test: a gap"), 7),
        (RuntimeError("test: a bug"), 1),
    ],
    ids=["cli_exit", "refusal", "statechart_error", "crash"],
)
def test_an_exception_no_step_caught_is_judged_and_the_engine_is_shut_down(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raised: Exception,
    code: int,
) -> None:
    """A raise after the engine is built and before it serves gets the code the verb's own
    handlers gave it; the engine is shut down first, its `shutdown_during_startup` recorded,
    and the lock given back."""
    shut: list[Engine] = []
    real_shutdown = Engine.shutdown

    async def shutdown(self: Engine) -> None:
        shut.append(self)
        await real_shutdown(self)

    def arm_archive(*args: Any) -> None:
        raise raised

    monkeypatch.setattr(Engine, "shutdown", shutdown)
    monkeypatch.setattr(runner_startup, "arm_archive", arm_archive)
    root = short_root / "root"
    assert _serve(monkeypatch, root, stop=False) == code
    assert len(shut) == 1
    assert _events(root)[-1] == "shutdown_during_startup"
    err = capsys.readouterr().err
    assert ("Traceback" in err) == (code == 1)
    acquire_run_root(root).release()


def test_an_exception_before_the_engine_exists_is_a_crash_with_its_traceback(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A raise no step caught before any engine was built: 1 and the traceback; no root."""

    def broken(access_map: Any) -> None:
        raise RuntimeError("test: a bug before the lock")

    monkeypatch.setattr(cli_run, "_preflight_launch", broken)
    assert _serve(monkeypatch, short_root / "root", stop=False) == 1
    err = capsys.readouterr().err
    assert "Traceback" in err and "test: a bug before the lock" in err
    assert not (short_root / "root" / "leader.lock").exists()


def test_a_refused_access_map_shuts_down_the_engine_it_built(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The map loaded before the root was claimed and fails to arm after the engine exists:
    the refusal's 2, with the engine shut down and `shutdown_during_startup` recorded."""
    from dsl41.runner_access import AccessControl, AccessError

    shut: list[Engine] = []
    real_shutdown = Engine.shutdown

    async def shutdown(self: Engine) -> None:
        shut.append(self)
        await real_shutdown(self)

    def arm(*args: Any) -> Any:
        raise AccessError("test: the map no longer loads")

    monkeypatch.setattr(cli_run, "_preflight_launch", lambda access_map: None)
    monkeypatch.setattr(AccessControl, "arm", arm)
    monkeypatch.setattr(Engine, "shutdown", shutdown)
    root = short_root / "root"
    code = _serve(monkeypatch, root, stop=False, access_map=short_root / "roles.toml")
    assert code == 2
    assert "test: the map no longer loads" in capsys.readouterr().err
    assert len(shut) == 1 and _events(root)[-1] == "shutdown_during_startup"


def test_a_failed_fallback_record_is_one_line_and_the_code_stands(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start refused after the engine exists records `shutdown_during_startup` best effort:
    a write that fails is one line, and the refusal's 2 stands."""
    real_append = SqliteStore.append

    def append(store: SqliteStore, *records: Any, **rows: Any) -> int:
        if any(r.payload.get("event") == "shutdown_during_startup" for r in records):
            raise sqlite3.OperationalError("database or disk is full")
        return real_append(store, *records, **rows)

    def arm_archive(*args: Any) -> None:
        raise EngineError("test: a refusal")

    monkeypatch.setattr(runner_startup, "arm_archive", arm_archive)
    monkeypatch.setattr(SqliteStore, "append", append)
    assert _serve(monkeypatch, short_root / "root", stop=False) == 2
    err = capsys.readouterr().err.splitlines()
    assert err.count("dsl41: the shutdown record was not written: database or disk is full") == 1


@pytest.mark.parametrize(("main_config", "code"), [(True, 2), (False, 1)], ids=["config", "legacy"])
def test_an_uncaught_os_error_is_a_refusal_only_under_config(main_config: bool, code: int) -> None:
    """An uncaught `OSError` is a refusal, 2, under `run --config`, and a crash, 1, under the
    legacy `run`."""
    assert cli_run._exit_for(OSError("test: a read"), main_config=main_config) == code


def test_a_raise_while_the_engine_serves_stops_the_loop_and_the_server(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raise once the loop runs and the socket is bound: the loop is cancelled, the server
    closed and the engine shut down before the code, 1, is decided."""

    async def broken(*args: Any) -> Any:
        raise RuntimeError("test: the wait for the end broke")

    monkeypatch.setattr(cli_run, "_await_run_end", broken)
    root = short_root / "root"
    assert _serve(monkeypatch, root, stop=False) == 1
    assert not (root / "control.sock").exists()
    assert "clean_shutdown" not in _events(root)
    acquire_run_root(root).release()


@pytest.mark.parametrize("code", [2, 0], ids=["refused", "stopped"])
def test_the_refusal_hook_is_attempted_before_the_leave(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A run refused with 2 attempts the `engine_refused` delivery inside the settle, before
    the leave ignores the stop signals (so a hook does not inherit the ignore); a delivery that
    raises changes nothing. Another code delivers nothing."""
    seen: list[tuple[str, object]] = []

    async def notify(hook: str, root: Path, event: str, **values: Any) -> None:
        seen.append((event, signal.getsignal(signal.SIGTERM)))
        raise RuntimeError("test: the hook could not be started")

    monkeypatch.setattr(cli_run, "notify_once", notify)
    refusal: dict[str, Any] = {"access_map": short_root / "missing.toml"} if code == 2 else {}
    hooks = HookSettings(status_hook="/bin/true")
    root = short_root / "root"
    assert _serve(monkeypatch, root, stop=not code, hook_settings=hooks, **refusal) == code
    assert [event for event, _ in seen] == (["engine_refused"] if code == 2 else [])
    assert all(handler is not signal.SIG_IGN for _, handler in seen)


@pytest.mark.parametrize("start", ["genesis", "restart"])
def test_a_refused_start_leaves_the_run_s_lock_to_the_leave(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    start: str,
) -> None:
    """One owner of the unlock: a start refused under the lock `dsl41 run` took does not give
    the lock back itself. The one release is the leave's, after the stop signals are ignored,
    so a failing unlock is one line and the refusal's 2 stands."""
    root = short_root / "root"
    if start == "restart":
        assert _serve(monkeypatch, root) == 0

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise EngineError("test: a refused start")

    monkeypatch.setattr(
        runner_startup, "_genesis" if start == "genesis" else "_check_journaled", refused
    )
    real = LeaderLock.release
    ignored: list[bool] = []

    def failing(self: LeaderLock) -> None:
        ignored.append(signal.getsignal(signal.SIGTERM) is signal.SIG_IGN)
        real(self)
        raise OSError("test: the unlock failed")

    monkeypatch.setattr(LeaderLock, "release", failing)
    capsys.readouterr()
    code = asyncio.run(
        cli_run._serve_run(
            lower_source(_JIL), root, start == "restart", [], profile=runtime_profile_from_cli()
        )
    )
    assert code == 2
    assert ignored == [True]
    err = capsys.readouterr().err.splitlines()
    assert "test: a refused start" in err
    line = "dsl41: the run root's lock release failed: OSError('test: the unlock failed')"
    assert err.count(line) == 1


def test_a_failed_inspected_store_close_in_a_refused_restart_keeps_the_refusal(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The restart's read of its private copy is refused, and closing that copy raises: one
    line, and the refusal's 2 stands."""
    root = short_root / "root"
    assert _serve(monkeypatch, root) == 0

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise EngineError("test: a refused start")

    real = SqliteStore.close

    def failing(self: SqliteStore) -> None:
        real(self)
        raise OSError("test: the close failed")

    monkeypatch.setattr(runner_startup, "_check_journaled", refused)
    monkeypatch.setattr(SqliteStore, "close", failing)
    capsys.readouterr()
    code = asyncio.run(
        cli_run._serve_run(lower_source(_JIL), root, True, [], profile=runtime_profile_from_cli())
    )
    assert code == 2
    err = capsys.readouterr().err.splitlines()
    line = "dsl41: the inspected store's close failed: OSError('test: the close failed')"
    assert err.count(line) == 1


@pytest.mark.usefixtures("cli_env")
def test_rehearse_keeps_its_exit_when_a_refused_root_s_unlock_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rehearse` has its own exit rules: its genesis takes the lock itself, so a refused
    root whose unlock raises ends with that raise, exit 1."""
    jil = tmp_path / "jobs.jil"
    jil.write_text(_JIL)

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise EngineError("test: a refused root")

    real = LeaderLock.release

    def failing(self: LeaderLock) -> None:
        real(self)
        raise OSError("test: the unlock failed")

    monkeypatch.setattr(runner_startup, "_genesis", refused)
    monkeypatch.setattr(LeaderLock, "release", failing)
    args = ["rehearse", str(jil), "--start", "2026-07-01T00:00:00", "--hours", "0.01"]
    result = CliRunner().invoke(app, [*args, "--run-root", str(tmp_path / "run")])
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, OSError)


_INTERRUPTS = {
    "interrupt": KeyboardInterrupt,
    "exit": lambda: SystemExit(42),
    "cancel": asyncio.CancelledError,
}


@pytest.mark.parametrize("where", ["before", "built", "serving"])
@pytest.mark.parametrize("kind", list(_INTERRUPTS))
def test_an_interrupt_settles_what_the_run_holds_and_goes_on_unchanged(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, kind: str, where: str
) -> None:
    """A `KeyboardInterrupt`, a `SystemExit` or a cancellation before the lock, or with an
    engine and the lock held. The server is closed and the engine shut down; an engine that
    never served records `shutdown_during_startup`; the leave gives the lock back; the
    exception goes on as it came, so the process ends as it would have."""
    shut: list[Engine] = []
    real_shutdown = Engine.shutdown

    async def shutdown(self: Engine) -> None:
        shut.append(self)
        await real_shutdown(self)

    def interrupted(*args: Any) -> Any:
        raise _INTERRUPTS[kind]()

    async def interrupted_wait(*args: Any) -> Any:
        raise _INTERRUPTS[kind]()

    monkeypatch.setattr(Engine, "shutdown", shutdown)
    if where == "before":
        monkeypatch.setattr(cli_run, "_preflight_launch", interrupted)
    elif where == "built":
        monkeypatch.setattr(runner_startup, "arm_archive", interrupted)
    else:
        monkeypatch.setattr(cli_run, "_await_run_end", interrupted_wait)
    root = short_root / "root"
    expected = {"interrupt": KeyboardInterrupt, "exit": SystemExit}.get(
        kind, asyncio.CancelledError
    )
    with pytest.raises(expected) as raised:
        asyncio.run(
            cli_run._serve_run(
                lower_source(_JIL), root, False, [], profile=runtime_profile_from_cli()
            )
        )
    if kind == "exit":
        assert raised.value.code == 42
    if where == "before":
        assert shut == [] and not (root / "leader.lock").exists()
        return
    assert len(shut) == 1
    assert not (root / "control.sock").exists()
    assert (_events(root)[-1] == "shutdown_during_startup") == (where == "built")
    acquire_run_root(root).release()


def test_a_cancellation_while_the_server_closes_still_shuts_the_engine_down(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean drain settles, and the main task is cancelled at the first yield of the
    server's close. The engine's shutdown still runs, before the unlock, and the cancellation
    goes on as it came."""
    steps: list[str] = []
    tasks: list[asyncio.Task[int]] = []
    real_close, real_shutdown, real_release = (
        ControlServer.close,
        Engine.shutdown,
        LeaderLock.release,
    )

    async def close(self: ControlServer) -> None:
        steps.append("server")
        tasks[0].cancel()
        await real_close(self)

    async def shutdown(self: Engine) -> None:
        steps.append("engine")
        await real_shutdown(self)

    def release(self: LeaderLock) -> None:
        steps.append("unlock")
        real_release(self)

    real_started = cli_run._await_started
    up = []

    async def started(engine: Engine, loop_task: Any) -> bool:
        answer = await real_started(engine, loop_task)
        up.append(True)
        return answer

    monkeypatch.setattr(ControlServer, "close", close)
    monkeypatch.setattr(Engine, "shutdown", shutdown)
    monkeypatch.setattr(LeaderLock, "release", release)
    monkeypatch.setattr(cli_run, "_await_started", started)
    root = short_root / "root"

    async def scenario() -> None:
        tasks.append(
            asyncio.ensure_future(
                cli_run._serve_run(
                    lower_source(_JIL), root, False, [], profile=runtime_profile_from_cli()
                )
            )
        )
        async with asyncio.timeout(TIMEOUT_S):
            while not up:
                await asyncio.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(TIMEOUT_S):
                await tasks[0]

    asyncio.run(scenario())
    assert steps == ["server", "engine", "unlock"]
    monkeypatch.undo()
    acquire_run_root(root).release()


def _attached(monkeypatch: pytest.MonkeyPatch, on_exit: Callable[[Any], Any]) -> list[Any]:
    """`--ui` with a stand-in TUI held at its detach: `exit()` lets its task finish through
    `on_exit`, whose result or raise is the task's. Answers the engine the run built, then the
    stand-in once it is attached."""
    engines: list[Any] = []
    real = cli_run._await_started

    async def started(engine: Engine, loop_task: Any) -> bool:
        engines.append(engine)
        return await real(engine, loop_task)

    class Viewer:
        def __init__(self) -> None:
            self.return_code = 0
            self.leave = asyncio.Event()

        def exit(self) -> None:
            self.leave.set()

        async def run_async(self) -> Any:
            await self.leave.wait()
            return on_exit(self)

    def attach(server_path: Path, owns_run: bool) -> Any:
        viewer = Viewer()
        engines.append(viewer)  # attached: the run serves
        return viewer, asyncio.ensure_future(viewer.run_async())

    monkeypatch.setattr(cli_run, "_await_started", started)
    monkeypatch.setattr(cli_run, "_attach_tui", attach)
    return engines


def _ui_run(monkeypatch: pytest.MonkeyPatch, root: Path, engines: list[Any], end: str) -> int:
    """The run with the stand-in TUI, ended by a SIGTERM or by a time-half stop once it is up."""

    async def scenario() -> int:
        serve = asyncio.ensure_future(
            cli_run._serve_run(
                lower_source(_JIL), root, False, [], profile=runtime_profile_from_cli(), ui=True
            )
        )
        async with asyncio.timeout(TIMEOUT_S):
            while len(engines) < 2:  # the engine, then the attached stand-in
                assert not serve.done(), serve.result()
                await asyncio.sleep(0.01)
        if end == "stop":
            signal.raise_signal(signal.SIGTERM)
        else:
            engines[0].failure.set(_fails(6))
        async with asyncio.timeout(TIMEOUT_S):
            return await serve

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    ("end", "at_exit", "code"),
    [
        ("stop", "raises", 1),
        ("stop", "returns_1", 1),
        ("stop", "chart", 7),
        ("time_half", "chart", 6),
        ("stop", "clean", 0),
    ],
    ids=["teardown_raises", "nonzero_return", "chart_after_0", "chart_after_6", "clean"],
)
def test_a_fault_while_the_tui_detaches_counts(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    end: str,
    at_exit: str,
    code: int,
) -> None:
    """The engine's faults are read before the TUI is detached, and the detach is part of the
    settle. The TUI's own teardown failing turns 0 into 1; a statechart error the engine meets
    while the TUI joins turns 0 into 7 and leaves an established 6 at 6."""

    def on_exit(viewer: Any) -> Any:
        if at_exit == "raises":
            raise RuntimeError("test: the viewer's teardown failed")
        if at_exit == "returns_1":
            viewer.return_code = 1
        if at_exit == "chart":
            engines[0].failure.set(UnhandledEvent("test: a gap while the viewer left"))
        return None

    engines = _attached(monkeypatch, on_exit)
    assert _ui_run(monkeypatch, short_root / "root", engines, end) == code
    err = capsys.readouterr().err.splitlines()
    tui = [line for line in err if line.startswith("TUI failed:")]
    assert bool(tui) == (at_exit in ("raises", "returns_1"))
    already = f"{STATECHART_LOG_PREFIX}: the engine had already stopped with exit 6"
    assert (already in err) == (end == "time_half")


def test_a_tui_whose_exit_raises_is_a_fault_of_the_settle(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`exit()` itself raises: the TUI's task is cancelled and the clean 0 becomes 1."""
    engines = _attached(monkeypatch, lambda viewer: None)
    real_attach = cli_run._attach_tui

    def attach(server_path: Path, owns_run: bool) -> Any:
        viewer, task = real_attach(server_path, owns_run)

        def broken() -> None:
            raise RuntimeError("test: exit() broke")

        viewer.exit = broken
        return viewer, task

    monkeypatch.setattr(cli_run, "_attach_tui", attach)
    assert _ui_run(monkeypatch, short_root / "root", engines, "stop") == 1
    assert "TUI failed: RuntimeError('test: exit() broke')" in capsys.readouterr().err


@pytest.mark.parametrize("met", [7, 6], ids=["statechart_error", "time_half_stop"])
def test_an_uncaught_raise_keeps_what_the_engine_had_met(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, met: int
) -> None:
    """The engine met a statechart error or a time-half stop, then a step of the run raised
    before the settle: the code is 7 or 6, not the raise's 1."""

    async def broken(engine: Engine, *args: Any) -> Any:
        engine.failure.set(_fails(met))
        raise RuntimeError("test: the wait for the end broke")

    monkeypatch.setattr(cli_run, "_await_run_end", broken)
    assert _serve(monkeypatch, short_root / "root", stop=False) == met


def test_a_signal_s_callback_queued_before_the_leave_does_nothing(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGHUP queues the access reload just as the leave begins. The callback runs after the
    unlock, when the loop turns again, and does nothing: no reload and no receipt."""
    from dsl41.runner_access import AccessControl
    from test_access import _map_granting, _receipts

    reloads: list[bool] = []
    real_reload = AccessControl.reload

    def reload(self: AccessControl) -> Any:
        reloads.append(True)
        return real_reload(self)

    ignore = cli_run._ignore_stop_signals

    def hup_then_ignore() -> None:
        signal.raise_signal(signal.SIGHUP)  # the forwarder queues the reload at once
        ignore()

    monkeypatch.setattr(AccessControl, "reload", reload)
    monkeypatch.setattr(cli_run, "_ignore_stop_signals", hup_then_ignore)
    roles = _map_granting(short_root / "roles.toml", "ops")
    root = short_root / "root"
    assert _serve(monkeypatch, root, access_map=roles) == 0
    assert reloads == []
    loaded = [r.get("generation") for r in _receipts(root) if "policy_loaded" in r.values()]
    assert loaded == [1]


def test_a_failed_inspection_close_leaves_a_restart_running(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The restart read a private copy of the store, and removing that copy fails after the
    engine was built: one line, and the engine serves and stops cleanly."""
    import contextlib

    root = short_root / "root"
    assert _serve(monkeypatch, root) == 0
    inspect = runner_startup._inspect_store

    @contextlib.contextmanager
    def failing(path: Path, *args: Any) -> Any:
        with inspect(path, *args) as store:
            yield store
        raise EngineError("test: the copy was not removed")

    monkeypatch.setattr(runner_startup, "_inspect_store", failing)
    capsys.readouterr()
    real = cli_run._await_started

    async def scenario() -> int:
        up = asyncio.Event()

        async def started(engine: Engine, loop_task: Any) -> bool:
            answer = await real(engine, loop_task)
            up.set()
            return answer

        monkeypatch.setattr(cli_run, "_await_started", started)
        serve = asyncio.ensure_future(
            cli_run._serve_run(
                lower_source(_JIL), root, True, [], profile=runtime_profile_from_cli()
            )
        )
        async with asyncio.timeout(TIMEOUT_S):
            await up.wait()
        signal.raise_signal(signal.SIGTERM)
        async with asyncio.timeout(TIMEOUT_S):
            return await serve

    assert asyncio.run(scenario()) == 0
    err = capsys.readouterr().err.splitlines()
    assert (
        err.count(
            "dsl41: the restart's inspection close failed:"
            " EngineError('test: the copy was not removed')"
        )
        == 1
    )


# ---- a real `dsl41 run` process


#: `dsl41 run` with an optional barrier: in the leave right after its ignore, at the
#: interpreter's exit after the loop closed, or at the first check under the lock; and an
#: optional failing store close
_BOOT = """
import atexit, pathlib, runpy, sys, time
from dsl41 import cli_run
from dsl41.runner_journal import Journal
gate, where, fail_close = sys.argv[1:4]
def barrier():
    pathlib.Path(gate).touch()
    while not pathlib.Path(gate + ".release").exists():
        time.sleep(0.01)
if where == "leave":
    ignore = cli_run._ignore_stop_signals
    def ignore_then_wait():
        ignore()
        barrier()
    cli_run._ignore_stop_signals = ignore_then_wait
elif where == "exit":
    atexit.register(barrier)
elif where == "owned":
    check = cli_run._check_genesis
    def check_then_wait(root, *, owned=False):
        if owned:
            barrier()
        return check(root, owned=owned)
    cli_run._check_genesis = check_then_wait
if fail_close:
    detach = Journal.detach
    def failing(self):
        detach(self)
        raise OSError("test: the close failed")
    Journal.detach = failing
sys.argv = ["dsl41", "run", *sys.argv[4:]]
runpy.run_module("dsl41", run_name="__main__")
"""


def _engine(
    base: Path,
    *args: str,
    stdout: Any,
    stderr: Any,
    gate: Path | None = None,
    where: str = "",
    fail_close: bool = False,
    jil: str = _JIL,
) -> subprocess.Popen[bytes]:
    estate = base / "estate.jil"
    estate.write_text(jil)
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            _BOOT,
            "" if gate is None else str(gate),
            where,
            "1" if fail_close else "",
            str(estate),
            "--run-root",
            str(base / "run"),
            *args,
        ],
        stdout=stdout,
        stderr=stderr,
    )


def _until(what: str, predicate: Callable[[], bool], process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + TIMEOUT_S
    while not predicate():
        assert process.poll() is None, f"the engine ended before {what}: {process.returncode}"
        assert time.monotonic() < deadline, f"no {what}"
        time.sleep(0.01)


def _up(log: Path) -> Callable[[], bool]:
    return lambda: "engine up; control socket:" in log.read_text()


def _ended(process: subprocess.Popen[bytes]) -> int:
    try:
        return process.wait(timeout=TIMEOUT_S)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


pytestmark_process = pytest.mark.usefixtures("cli_env")


@pytestmark_process
@pytest.mark.parametrize("where", ["leave", "exit"])
@pytest.mark.parametrize(
    "sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name
)
def test_a_stop_signal_after_the_code_is_decided_does_not_end_the_process(
    short_root: Path, sig: signal.Signals, where: str
) -> None:
    """BUG-13: the drain decided 0, and the process waits at a barrier in the leave, right
    after its ignore, or at the interpreter's exit, after the loop closed. A TERM, an INT or a
    HUP that arrives now is ignored: the process ends with its code, not killed by the signal,
    and its last line is written."""
    log, gate = short_root / "engine.log", short_root / "gate"
    release = Path(f"{gate}.release")
    with log.open("wb") as output:
        process = _engine(
            short_root, stdout=output, stderr=subprocess.STDOUT, gate=gate, where=where
        )
    try:
        _until("engine up", _up(log), process)
        process.send_signal(signal.SIGTERM)  # the stop
        _until("the barrier", gate.exists, process)
        process.send_signal(sig)  # pending at once: a default action would end the process
        release.touch()
        assert _ended(process) == 0, log.read_text()
    finally:
        release.touch()
        _ended(process)
    assert log.read_text().splitlines()[-1] == "engine stopped: clean_shutdown"


@pytestmark_process
def test_a_broken_stdout_after_a_clean_stop_exits_0_with_one_line(short_root: Path) -> None:
    """The reader of standard output went away. The last line cannot be written: one line on
    standard error, and the code stays 0."""
    err = short_root / "engine.err"
    with err.open("wb") as errors:
        process = _engine(short_root, stdout=subprocess.PIPE, stderr=errors)
    try:
        assert process.stdout is not None
        while b"engine up; control socket:" not in process.stdout.readline():
            assert process.poll() is None, err.read_text()
        process.stdout.close()
        process.send_signal(signal.SIGTERM)
        assert _ended(process) == 0, err.read_text()
    finally:
        _ended(process)
    lines = err.read_text().splitlines()
    assert [line for line in lines if "the last line was not written" in line] == [
        "dsl41: the last line was not written: BrokenPipeError(32, 'Broken pipe')"
    ]


@pytestmark_process
def test_a_broken_stderr_cannot_turn_the_code_into_120(short_root: Path) -> None:
    """The reader of standard error went away and the store's close fails: its line cannot be
    written and stays in the stream's buffer. The stream is made safe before the interpreter's
    own flush at exit, which would otherwise fail and exit 120."""
    log = short_root / "engine.log"
    with log.open("wb") as output:
        process = _engine(short_root, stdout=output, stderr=subprocess.PIPE, fail_close=True)
    try:
        _until("engine up", _up(log), process)
        assert process.stderr is not None
        process.stderr.close()
        process.send_signal(signal.SIGTERM)
        assert _ended(process) == 0, log.read_text()
    finally:
        _ended(process)
    assert log.read_text().splitlines()[-1] == "engine stopped: clean_shutdown"


@pytestmark_process
@pytest.mark.usefixtures("owned_processes")
def test_a_second_stop_signal_during_a_drain_moves_its_deadline_to_now(short_root: Path) -> None:
    """The first TERM drains and asks the job to stop; the job ignores the TERM and has a
    grace of 600 s. A second TERM moves the deadline to now: the drain ends unclean with the
    attempt named while the job still runs, and the engine exits 0. The settle waits for the
    job's wrapper, so the test ends the job once the shutdown record is written. The job
    says when its trap is installed, and the first TERM waits for that."""
    marker, ready = short_root / "termed", short_root / "trapped"
    script = short_root / "stubborn.sh"
    script.write_text(
        f'trap "echo term > {marker}" TERM\necho $$ > {ready}.tmp\nmv {ready}.tmp {ready}\n'
        "while :; do sleep 0.05; done\n"
    )
    jil = f"insert_job: j\njob_type: c\ncommand: exec /bin/sh {script}\nmachine: localhost\n"
    log = short_root / "engine.log"
    root = short_root / "run"
    with log.open("wb") as output:
        process = _engine(
            short_root, "--grace-term", "600", stdout=output, stderr=subprocess.STDOUT, jil=jil
        )
    try:
        _until("engine up", _up(log), process)
        result = CliRunner().invoke(
            app, ["sendevent", "STARTJOB", "--job", "j", "-S", str(root / "control.sock")]
        )
        assert result.exit_code == 0, result.output
        _until("the job's trap", ready.exists, process)
        process.send_signal(signal.SIGTERM)
        _until("the drain's stop", marker.exists, process)
        process.send_signal(signal.SIGTERM)
        _until("the drain's end", lambda: "unclean_shutdown" in _events(root), process)
        os.kill(int(ready.read_text()), signal.SIGKILL)
        assert _ended(process) == 0, log.read_text()
    finally:
        _ended(process)
    assert log.read_text().splitlines()[-1] == "engine stopped: unclean_shutdown"
    [unclean] = [
        r.payload
        for _, r in read_records(root / "engine.db")
        if r.kind == "engine" and r.payload["event"] == "unclean_shutdown"
    ]
    assert len(unclean["unsettled"]) == 1


#: an access map that grants this test's user the adm tier on the socket
def _roles(base: Path) -> Path:
    import grp
    import pwd

    roles = base / "roles.toml"
    roles.write_text(
        f'format_version = 1\nsocket_group = "{grp.getgrgid(os.getegid()).gr_name}"\n'
        f'[[binding]]\nsubject = "user:os/{pwd.getpwuid(os.geteuid()).pw_name}"\ntier = "adm"\n'
    )
    roles.chmod(0o600)
    return roles


@pytestmark_process
@pytest.mark.parametrize("armed", [False, True], ids=["no_access_map", "access_map"])
def test_a_sighup_while_the_engine_serves_never_ends_it(short_root: Path, armed: bool) -> None:
    """With an access map, a SIGHUP reloads it and writes the receipt. Without one, it writes
    one line and changes nothing. Either way the engine serves on and a stop then exits 0."""
    log = short_root / "engine.log"
    root = short_root / "run"
    args = ["--access-map", str(_roles(short_root))] if armed else []
    with log.open("wb") as output:
        process = _engine(short_root, *args, stdout=output, stderr=subprocess.STDOUT)
    try:
        _until("engine up", _up(log), process)
        process.send_signal(signal.SIGHUP)
        if armed:
            from test_access import _receipts

            def reloaded() -> bool:
                return any(
                    "policy_loaded" in r.values() and r.get("generation") == 2
                    for r in _receipts(root)
                )

            _until("the reload's receipt", reloaded, process)
        else:
            line = "dsl41: SIGHUP: no access map is armed; nothing was reloaded"
            _until("the SIGHUP's line", lambda: line in log.read_text(), process)
        process.send_signal(signal.SIGTERM)
        assert _ended(process) == 0, log.read_text()
    finally:
        _ended(process)
    assert log.read_text().splitlines()[-1] == "engine stopped: clean_shutdown"


@pytestmark_process
def test_a_sighup_at_the_first_check_under_the_lock_does_not_end_the_engine(
    short_root: Path,
) -> None:
    """The engine holds the run root's lock and has not yet built its engine. A SIGHUP there is
    one line, the run goes on, and an ordinary stop then exits 0."""
    log, gate = short_root / "engine.log", short_root / "gate"
    with log.open("wb") as output:
        process = _engine(
            short_root, stdout=output, stderr=subprocess.STDOUT, gate=gate, where="owned"
        )
    try:
        _until("the owned check", gate.exists, process)
        assert (short_root / "run" / "leader.lock").exists()
        process.send_signal(signal.SIGHUP)  # pending at once: a default action would end it
        Path(f"{gate}.release").touch()
        _until("engine up", _up(log), process)
        assert "dsl41: SIGHUP: no access map is armed; nothing was reloaded" in log.read_text()
        process.send_signal(signal.SIGTERM)
        assert _ended(process) == 0, log.read_text()
    finally:
        Path(f"{gate}.release").touch()
        _ended(process)
    assert log.read_text().splitlines()[-1] == "engine stopped: clean_shutdown"
