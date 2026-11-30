"""The engine's stops through the attempt and engine lifecycle charts (spec-wiring 2b, DL-426).

The scenarios of spec-drain and spec-crash run against real wrappers on the real clock: a drain
with 0, 1 and 20 attempts, a command that ignores TERM, a natural exit during STOPPING, a second
stop, a crash in DRAINING and its restart, the interruption rule for an idempotent job, a marked
job and a run the oracle ended during the drain, and a SET_GLOBAL admitted just before and just
after `stop_requested`. Every stop goes through the wrapper: a KILLJOB writes its `kill` line,
every other stop closes the pipe, and the attempt ends when the wrapper exits (DL-576). A stop's
record keeps the command's own end in `observed`. Assertions read the recorded order, never
elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from store_surgery import rows

from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import LocalCommandAdapter
from dsl41.runner_admission import Envelope
from dsl41.runner_clock import RealClock
from dsl41.runner_config import EngineSettings, RuntimeProfile
from dsl41.runner_journal import is_valid_run_id
from dsl41.runner_startup import resume_run, start_run

#: short graces, so a ladder that has to KILL takes half a second
GRACE = EngineSettings(grace_term_s=0.5, grace_kill_s=1.0)
#: the deadline the scenarios never reach unless they say so
TIMEOUT_S = 30.0


def _jil(jobs: dict[str, str], extra: str = "") -> str:
    return "".join(
        f"insert_job: {job}\njob_type: c\ncommand: {cmd}\n{extra}\n" for job, cmd in jobs.items()
    )


def _script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / f"{name}.sh"
    path.write_text(body)
    # `exec`, so the script is the group's leader on every /bin/sh: dash forks for `-c`
    return f"exec /bin/sh {path}"


def _armed(tmp_path: Path, name: str) -> Path:
    """The file a command's script touches once its trap is set: a stop sent after it is seen
    reaches the trap, whatever the scheduler did (readiness from the command, never from
    `spawn.json` or a timer)."""
    return tmp_path / f"{name}.armed"


def _start(
    run_root: Path,
    text: str,
    *,
    settings: EngineSettings = GRACE,
    marked: dict[str, str] | None = None,
    signals: tuple[int, ...] = (2, 9),
) -> Engine:
    return start_run(
        lower_source(text),
        run_root,
        clock=RealClock(),
        adapters={"CMD": LocalCommandAdapter(grace_seconds=settings.grace_term_s)},
        hold_open=True,
        settings=settings,
        non_idempotent=marked,
        launched=RuntimeProfile(kill_signals=signals),
    )


async def _resume(run_root: Path, text: str, *, settings: EngineSettings = GRACE) -> Engine:
    return await resume_run(
        lower_source(text),
        run_root,
        clock=RealClock(),
        adapters={"CMD": LocalCommandAdapter(grace_seconds=settings.grace_term_s)},
        hold_open=True,
        settings=settings,
    )


def _start_jobs(engine: Engine, *jobs: str) -> None:
    for job in jobs:
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": job}))


async def _spawned(run_root: Path, job: str, run: int = 1, n: int = 1) -> None:
    path = run_root / "runs" / f"{job}.{run}" / str(n) / "spawn.json"
    async with asyncio.timeout(TIMEOUT_S):
        while not path.exists():
            await asyncio.sleep(0.01)


async def _until(predicate: Any) -> None:
    async with asyncio.timeout(TIMEOUT_S):
        while not predicate():
            await asyncio.sleep(0.01)


async def _finish(engine: Engine, loop: asyncio.Future[Any]) -> None:
    original = sys.exception()
    try:
        async with asyncio.timeout(TIMEOUT_S):
            if loop.done():
                await loop
            if not engine.draining:
                stop = engine.request_stop()
                done, _ = await asyncio.wait({stop, loop}, return_when=asyncio.FIRST_COMPLETED)
                if loop in done:
                    await loop
                if stop.done():
                    stop.result()
                else:
                    stop.cancel()
            await loop
    except BaseException as exc:
        if original is None:
            original = exc
            raise
        if exc is not original:
            original.add_note("loop cleanup: " + repr(exc))
    finally:
        try:
            async with asyncio.timeout(TIMEOUT_S):
                await engine.shutdown()
        except BaseException as exc:
            if original is None:
                original = exc
                raise
            original.add_note("shutdown cleanup: " + repr(exc))
        finally:
            try:
                assert engine.journal is not None
                engine.journal.close()
            except BaseException as exc:
                if original is None:
                    raise
                original.add_note("journal cleanup: " + repr(exc))


def test_finish_after_completed_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario():
        engine = _start(tmp_path / "run", _jil({"j": "true"}))
        closed = []
        close = engine.journal.close

        def closing():
            close()
            closed.append(True)

        monkeypatch.setattr(engine.journal, "close", closing)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        async with asyncio.timeout(5):
            await engine.request_stop()
            await loop
            stop = engine.request_stop()
            assert loop.done() and not stop.done()
            await _finish(engine, loop)
        assert stop.done() and closed == [True]

    asyncio.run(scenario())


@pytest.mark.parametrize("body_failed", [False, True])
@pytest.mark.parametrize("shutdown", ["raises", "timeout"])
def test_finish_preserves_failure_through_cleanup(
    monkeypatch: pytest.MonkeyPatch, body_failed: bool, shutdown: str
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "TIMEOUT_S", 0.05)
    primary = AssertionError("body failed" if body_failed else "loop failed")
    closed = []

    async def failed():
        raise primary if not body_failed else RuntimeError("loop failed too")

    async def shutdown_engine():
        if shutdown == "timeout":
            await asyncio.Event().wait()
        raise OSError("shutdown failed")

    def close():
        closed.append(True)
        raise OSError("journal close failed")

    async def scenario():
        loop = asyncio.create_task(failed())
        await asyncio.gather(loop, return_exceptions=True)
        engine = SimpleNamespace(
            draining=True, shutdown=shutdown_engine, journal=SimpleNamespace(close=close)
        )
        with pytest.raises(AssertionError) as caught:
            if body_failed:
                try:
                    raise primary
                finally:
                    await _finish(engine, loop)
            else:
                await _finish(engine, loop)
        assert caught.value is primary and closed == [True]
        assert any("shutdown cleanup" in note for note in primary.__notes__)
        assert any("journal cleanup" in note for note in primary.__notes__)

    asyncio.run(scenario())


def test_failure_after_readiness_cleans_pre_record_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import alive_as, cleanup_owned_processes
    from dsl41.runner_procid import proc_start_token
    from dsl41.runner_wrapper import PAUSE_ENV
    from test_kill_signals import signal_command

    command, ready, _ = signal_command(tmp_path, name="child_" + "x" * 80, exits=(15,))
    monkeypatch.setenv("COLUMNS", "40")
    monkeypatch.setenv(PAUSE_ENV, "post_spawn_pre_record")

    async def scenario():
        engine = _start(tmp_path / "run", _jil({"j": command}))
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            _start_jobs(engine, "j")
            await _until(lambda: ready.exists() and ready.read_text().strip().isdigit())
            launch = engine.attempt_facts(engine.attempt_view("j")["run_id"]).launch
            wrapper = launch.proc.pid
            wrapper_token = proc_start_token(wrapper)
            await _until(lambda: _wrapper_stopped(wrapper))
            assert not (launch.spool / "spawn.json").exists()
            child = int(ready.read_text())
            child_token = proc_start_token(child)
            full_command = subprocess.run(
                ["ps", "-ww", "-p", str(child), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            before = f"pid={child} token={child_token!r} ps={full_command!r}"
            assert child_token is not None and alive_as(child, child_token), before
            assert full_command.returncode == 0 and str(ready.with_suffix(".py")) in (
                full_command.stdout
            ), before
            print("before cleanup:", before)
            with pytest.raises(AssertionError, match="injected after readiness"):
                try:
                    raise AssertionError("injected after readiness")
                finally:
                    survivors = cleanup_owned_processes(tmp_path)
            print("cleanup report:", survivors)
            assert len(survivors) == 1 and str(ready) in survivors[0], (before, survivors)
            assert f"pid={child}" in survivors[0] and f"token={child_token!r}" in survivors[0]
            assert not alive_as(child, child_token), (before, survivors)
        finally:
            if wrapper is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)
            await _finish(engine, loop)
        assert not alive_as(wrapper, wrapper_token)

    asyncio.run(scenario())


def test_cleanup_owned_processes_reports_empty_ready(tmp_path: Path) -> None:
    from conftest import alive_as, cleanup_owned_processes
    from dsl41.runner_procid import proc_start_token

    (tmp_path / "empty.ready").touch()
    script = tmp_path / "child.py"
    script.write_text("import time\ntime.sleep(60)\n")
    child = subprocess.Popen([sys.executable, str(script)])
    try:
        token = proc_start_token(child.pid)
        assert token is not None and alive_as(child.pid, token)
        ready = tmp_path / "child.ready"
        ready.write_text(str(child.pid))
        evidence: list[str] = []
        reports = cleanup_owned_processes(tmp_path, evidence=evidence)
        assert len(reports) == 2, (reports, evidence)
        assert any("invalid readiness" in report and "empty.ready" in report for report in reports)
        assert any(f"pid={child.pid}" in report and str(ready) in report for report in reports)
        assert not alive_as(child.pid, token), (reports, evidence)
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.parametrize("rejected", ["command", "ps", "token"])
def test_cleanup_owned_processes_reports_unverified_without_signalling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected: str
) -> None:
    from conftest import cleanup_owned_processes
    from dsl41 import runner_procid

    script = tmp_path / "child.py"
    started = tmp_path / "started"
    script.write_text(
        f"import time\nfrom pathlib import Path\nPath({str(started)!r}).touch()\ntime.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, str(script)])
    try:
        asyncio.run(_until(started.exists))
        (tmp_path / "child.ready").write_text(str(child.pid))
        (tmp_path / "spawn.json").write_text(
            json.dumps(
                {
                    "command_pid": child.pid,
                    "command_start_time": runner_procid.proc_start_token(child.pid),
                }
            )
        )
        if rejected == "command":
            script.unlink()
        elif rejected == "ps":
            run = subprocess.run

            def failed_ps(args, **kwargs):
                if args[:2] == ["ps", "-ww"]:
                    return subprocess.CompletedProcess(args, 1, "", "injected ps failure")
                return run(args, **kwargs)

            monkeypatch.setattr(subprocess, "run", failed_ps)
        else:
            monkeypatch.setattr(runner_procid, "proc_start_token", lambda pid: None)
        reports = cleanup_owned_processes(tmp_path)
        assert len(reports) == 1 and reports[0].startswith("unverified "), reports
        assert "stdout=" in reports[0] and "token=" in reports[0] and "alive=True" in reports[0]
        assert child.poll() is None  # no signal reached it
    finally:
        child.terminate()
        child.wait(timeout=5)


def _kinds(run_root: Path, kind: str) -> list[dict[str, Any]]:
    return [body for _, k, body in rows(run_root) if k == kind]


def _engine_events(run_root: Path) -> list[str]:
    return [body["event"] for body in _kinds(run_root, "engine")]


def _plans(run_root: Path) -> list[dict[str, Any]]:
    return [body for body in _kinds(run_root, "follow_up") if body["event"] == "plan"]


# ------------------------------------------------------------------- the drain


@pytest.mark.parametrize("count", [0, 1, 20], ids=["none", "one", "twenty"])
def test_a_drain_stops_every_attempt_and_records_a_clean_shutdown(
    tmp_path: Path, count: int
) -> None:
    """spec-drain: `stop_requested` takes the engine to DRAINING, every unsettled attempt gets
    `stop` with cause `engine_stop`, its wrapper ends it, and once every plan is done the engine
    snapshots, records `clean_shutdown` and exits 0. Each idempotent attempt's plan is a rerun
    whose dispatch waits for the restart."""
    jobs = {f"j{i:02}": "sleep 30" for i in range(count)} or {"idle": "sleep 30"}
    run_root = tmp_path / "run"
    states: list[str] = []

    async def scenario() -> Engine:
        engine = _start(run_root, _jil(jobs))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        started = list(jobs)[:count]
        _start_jobs(engine, *started)
        for job in started:
            await _spawned(run_root, job)
        await _until(lambda: all(engine.attempt_view(job) is not None for job in started))
        states.append(await engine.request_stop())
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(scenario())
    assert states == ["STOPPED" if count == 0 else "DRAINING"]
    assert (engine.exit_code, engine.leaving_record) == (0, "clean_shutdown")
    # the record first, then the snapshot that covers it (Astra N1)
    assert _engine_events(run_root) == ["started", "draining", "clean_shutdown", "snapshot"]
    outcomes = _kinds(run_root, "outcome")
    assert len(outcomes) == count
    assert {(o["outcome"], o["cause"]) for o in outcomes} <= {("stopped", "engine_stop")}
    plans = _plans(run_root)
    assert [p["plan"] for p in plans] == ["rerun"] * count
    # the replacement is named before it can run, and no dispatch or done mark followed
    assert all(is_valid_run_id(p["steps"][0]["attempt"]) for p in plans)
    events = [b["event"] for b in _kinds(run_root, "follow_up")]
    assert events == ["plan"] * count
    assert len(_kinds(run_root, "dispatch")) == count
    assert all(rt.status == "RUNNING" for rt in engine.oracle.store.job.values() if rt.run_number)


def test_a_command_that_ignores_term_is_killed_after_the_grace(tmp_path: Path) -> None:
    """The closed pipe: the wrapper sends TERM, waits `grace_term_s`, then KILL, and records
    the KILL inside its `terminated` record; the outcome is this attempt's stop (DL-576)."""
    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "stubborn")
    command = _script(tmp_path, "stubborn", f"trap '' TERM\ntouch {armed}\nsleep 30\n")

    async def scenario() -> None:
        engine = _start(run_root, _jil({"j": command}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)
        await _until(lambda: engine.attempt_view("j") is not None)
        await engine.request_stop()
        await _finish(engine, loop)

    asyncio.run(scenario())
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "engine_stop")
    status = ended["status"]
    assert (status["wrapper_outcome"], status["cause"]) == ("terminated", "parent lost")
    assert status["observed"] == {"outcome": "signaled", "signal": 9}
    assert _engine_events(run_root)[-2:] == ["clean_shutdown", "snapshot"]


def test_an_exit_during_the_stop_is_the_stop_s_and_reruns(tmp_path: Path) -> None:
    """DL-426: a command that traps TERM and exits during STOPPING ends `stopped`, never
    `natural`: its exit code would otherwise feed FAILURE and cascade. The history's exit code
    is the command's own, from `observed` (DL-576)."""
    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "trapper")
    command = _script(
        tmp_path, "trapper", f"trap 'exit 3' TERM\ntouch {armed}\nsleep 30 &\nwait $!\n"
    )

    async def scenario() -> Engine:
        engine = _start(run_root, _jil({"j": command}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)
        await _until(lambda: engine.attempt_view("j") is not None)
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(scenario())
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["status"]["observed"]["exit_code"]) == ("stopped", 3)
    assert [p["plan"] for p in _plans(run_root)] == ["rerun"]
    assert engine.oracle.store.job["j"].status == "RUNNING"  # the oracle was told nothing


def test_a_second_stop_moves_the_deadline_to_now_and_the_restart_reruns(tmp_path: Path) -> None:
    """spec-drain: a second `stop_requested` while draining moves the deadline to now, so the
    drain ends unclean with the attempt that is still in its grace named. The engine exits 0;
    the wrapper records the closed pipe's kill, which the restart reads as the stop the
    shutdown record names (DL-576), and reruns the same run with the same DSL41_JOB,
    DSL41_RUN_NUMBER and DSL41_SCHEDULED_AT and DSL41_ATTEMPT 2."""
    run_root = tmp_path / "run"
    seen = tmp_path / "seen"
    armed = _armed(tmp_path, "twice")
    body = (
        f'echo "$DSL41_JOB|$DSL41_RUN_NUMBER|$DSL41_SCHEDULED_AT|$DSL41_ATTEMPT" >> {seen}\n'
        f'if [ "$DSL41_ATTEMPT" = 1 ]; then trap "" TERM; touch {armed}; sleep 30; fi\n'
    )
    text = _jil({"j": _script(tmp_path, "twice", body)})
    slow = EngineSettings(grace_term_s=2.0, grace_kill_s=1.0)
    states: list[str] = []

    async def first() -> Engine:
        engine = _start(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)  # attempt 1 wrote its line and ignores TERM
        await _until(lambda: engine.attempt_view("j") is not None)
        states.append(await engine.request_stop())
        states.append(await engine.request_stop())
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(first())
    assert states == ["DRAINING", "DRAINING"]
    assert (engine.exit_code, engine.leaving_record) == (0, "unclean_shutdown")
    [unclean] = [b for b in _kinds(run_root, "engine") if b["event"] == "unclean_shutdown"]
    [dispatch] = _kinds(run_root, "dispatch")
    assert unclean["unsettled"] == [dispatch["attempt"]]
    assert _kinds(run_root, "outcome") == []  # unsettled: the restart settles it
    # the teardown waited for the wrapper: its record is there before the restart, so the
    # restart reads it, not a missing record inside the wrapper's grace (DL-580)
    status = json.loads((run_root / "runs" / "j.1" / "1" / "status.json").read_text())
    assert status["observed"] == {"outcome": "signaled", "signal": signal.SIGKILL}

    async def restart() -> Engine:
        engine = await _resume(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _until(lambda: engine.oracle.store.job["j"].status == "SUCCESS")
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    asyncio.run(restart())
    [lost, finished] = _kinds(run_root, "outcome")
    assert (lost["outcome"], lost["cause"]) == ("stopped", "engine_stop")
    assert finished["outcome"] == "natural"
    first_line, second_line = seen.read_text().splitlines()
    assert first_line.split("|")[:3] == second_line.split("|")[:3]
    assert (first_line.split("|")[3], second_line.split("|")[3]) == ("1", "2")
    first_dispatch, second_dispatch = _kinds(run_root, "dispatch")
    assert "after" not in first_dispatch and first_dispatch["spool"].endswith("/j.1/1")
    assert second_dispatch["after"] == "engine_stop"
    assert second_dispatch["spool"].endswith("/j.1/2")


def test_a_crash_while_draining_is_reported_at_the_restart(tmp_path: Path) -> None:
    """spec-drain "Crash in DRAINING": the engine dies after its `draining` record and before a
    shutdown record. The restart settles the attempt through its spool, the drain's stop its
    cause, and journals `drain_interrupted` from the replayed lifecycle, before `engine
    started`."""
    run_root = tmp_path / "run"
    command = _script(tmp_path, "stubborn", "trap '' TERM\nsleep 30\n")
    text = _jil({"j": command})
    slow = EngineSettings(grace_term_s=5.0, grace_kill_s=1.0)

    async def crash() -> None:
        engine = _start(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        await engine.request_stop()
        loop.cancel()  # the engine dies mid-drain: no shutdown record
        await asyncio.gather(loop, return_exceptions=True)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(crash())
    assert _engine_events(run_root) == ["started", "draining"]

    async def restart() -> None:
        engine = await _resume(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _until(engine.started.is_set)
        await engine.request_stop()
        await _finish(engine, loop)

    asyncio.run(restart())
    events = _engine_events(run_root)
    assert events[:4] == ["started", "draining", "drain_interrupted", "started"]
    [ended, *_] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "engine_stop")


# ------------------------------------------------------------------- the interruption rule


def test_a_marked_job_is_held_with_its_evidence_and_an_idempotent_one_reruns(
    tmp_path: Path,
) -> None:
    """spec-crash: an interrupted attempt of a job named in `non-idempotent.toml` is one oracle
    transition, FAILURE with cause `interrupted` that holds the job, so its own failure
    condition starts nothing (Astra B1), and `query` shows the evidence until its next start;
    an idempotent job's run is dispatched again at the restart."""
    run_root = tmp_path / "run"
    text = _jil({"idem": "sleep 30"}) + _jil({"marked": "sleep 30"}, "condition: f(marked)\n")
    marked = {"marked": "posts twice"}

    async def drain() -> None:
        engine = _start(run_root, text, marked=marked)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "idem")
        engine.inject(
            Event(at=engine.clock.now(), kind="FORCE_STARTJOB", payload={"job": "marked"})
        )
        for job in ("idem", "marked"):
            await _spawned(run_root, job)
        await _until(lambda: engine.attempt_view("marked") is not None)
        await engine.request_stop()
        await _finish(engine, loop)
        assert engine.oracle.store.job["marked"].on_hold
        held = engine.evidence["marked"]
        assert (held["kind"], held["cause"], held["run_number"]) == ("stopped", "engine_stop", 1)

    asyncio.run(drain())
    plans = {p["job"]: p for p in _plans(run_root)}
    assert (plans["idem"]["plan"], plans["marked"]["plan"]) == ("rerun", "hold")
    assert plans["marked"]["evidence"]["attempt"] == "marked.1.1"
    fed = [b for b in _kinds(run_root, "input") if b.get("payload", {}).get("job") == "marked"]
    [held_input] = [b for b in fed if b["payload"].get("hold")]
    assert (held_input["kind"], held_input["payload"]["cause"]) == ("STATUS", "interrupted")
    # its own `f(marked)` condition started no second run, not even an owed one
    assert [b["job"] for b in _kinds(run_root, "dispatch_pending")] == []

    async def restart() -> Engine:
        engine = await _resume(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _spawned(run_root, "idem", n=2)
        await _until(lambda: engine.attempt_view("idem") is not None)
        view = engine.attempt_view("idem")
        assert view is not None and (view["n"], view["after"]) == (2, "engine_stop")
        assert engine.evidence["marked"]["attempt"] == "marked.1.1"  # it survived the restart
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(restart())
    marked_row = engine.oracle.store.job["marked"]
    assert (marked_row.status, marked_row.on_hold) == ("FAILURE", True)


def test_a_run_the_oracle_ends_during_the_drain_is_not_replaced(tmp_path: Path) -> None:
    """Rule step 3: a `term_run_time` that fires while the attempt stops ends the run. The
    command's late exit is the stop's, and the plan is `none`: the oracle's own end stands and
    nothing reruns. The run's minute-long `term_run_time` makes this the one slow scenario."""
    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "lingers")
    command = _script(
        tmp_path, "lingers", f"trap 'sleep 65; exit 0' TERM\ntouch {armed}\nsleep 120 &\nwait $!\n"
    )
    text = _jil({"j": command}, "term_run_time: 1\n")
    slow = EngineSettings(grace_term_s=75.0, grace_kill_s=1.0)

    async def scenario() -> Engine:
        engine = _start(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)
        await _until(lambda: engine.attempt_view("j") is not None)
        await engine.request_stop()
        async with asyncio.timeout(120):
            await loop
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(scenario())
    assert engine.oracle.store.job["j"].status == "TERMINATED"
    assert engine.leaving_record == "clean_shutdown"
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"], ended["status"]["observed"]["exit_code"]) == (
        "stopped",
        "engine_stop",
        0,
    )
    assert [p["plan"] for p in _plans(run_root)] == ["none"]


# ------------------------------------------------------------------- one side of the stop


def test_a_mutation_is_admitted_wholly_before_the_stop_or_refused_after_it(tmp_path: Path) -> None:
    """spec-wiring 2b: `stop_requested` is a step of the single writer. A SET_GLOBAL queued
    before it applies; one queued after it is admitted with a rejected decision that names
    `engine_draining`, its time half applied; an exact retry is answered from that decision."""
    run_root = tmp_path / "run"
    name = "EMEA_REC_GATE_C"  # examples/nightbank/estate/small/emea.jil

    def set_gate(engine: Engine, request_id: str, value: str, rev: int) -> Any:
        event = Event(
            at=engine.clock.now(), kind="SET_GLOBAL", payload={"name": name, "value": value}
        )
        return engine.submit(event, Envelope(request_id=request_id, expect={f"global:{name}": rev}))

    async def scenario() -> tuple[Engine, list[Any]]:
        engine = _start(run_root, _jil({"j": "sleep 30"}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        before = set_gate(engine, "before", "OPEN", 0)
        stop = engine.request_stop()
        after = set_gate(engine, "after", "SHUT", 1)
        answers = [await before, await stop, await after]
        answers.append(await set_gate(engine, "after", "SHUT", 1))  # the exact retry
        await _finish(engine, loop)
        return engine, answers

    engine, (before, state, after, retry) = asyncio.run(scenario())
    assert (before.decision, state) == ("applied", "DRAINING")
    assert (after.decision, after.code) == ("rejected", "engine_draining")
    assert retry == after
    assert engine.oracle.store.globals_[name].value == "OPEN"
    decisions = {b["request_id"]: b for b in _kinds(run_root, "decision")}
    assert decisions["after"]["code"] == "engine_draining"
    order = [
        b["event"] if k == "engine" else b["request_id"]
        for _, k, b in rows(run_root)
        if k == "engine" or (k == "decision" and b["request_id"] in ("before", "after"))
    ]
    assert order.index("before") < order.index("draining") < order.index("after")


# ------------------------------------------------------------------- the attempt's identity


def test_an_attempt_and_its_replacement_keep_one_identity_through_the_store(
    tmp_path: Path,
) -> None:
    """The attempt's durable identity is the dispatch's uuid4 (DL-118); its ordinal names the
    spool and the display (integration pass M4). A tier-driven first dispatch and a committed
    rerun survive the journal and a snapshot restore with the same identity in the tier, the
    plan, the environment (DSL41_ATTEMPT is the ordinal) and the spool."""
    run_root = tmp_path / "run"
    text = _jil({"j": "sleep 30"})

    async def drain() -> str:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None
        assert engine.attempts.knows(view["run_id"])  # keyed by the run id
        await engine.request_stop()
        await _finish(engine, loop)
        return str(view["run_id"])

    first = asyncio.run(drain())
    [dispatch] = _kinds(run_root, "dispatch")
    [plan] = _plans(run_root)
    [step] = plan["steps"]
    assert (dispatch["attempt"], dispatch["ordinal"], dispatch["env"]["DSL41_ATTEMPT"]) == (
        first,
        1,
        "1",
    )
    assert dispatch["spool"] == str(run_root / "runs" / "j.1" / "1")
    assert plan["attempt"] == first and is_valid_run_id(step["attempt"])
    assert (step["ordinal"], step["env"]["DSL41_ATTEMPT"]) == (2, "2")
    # the drain's snapshot holds the open plan; the restart reads it from there
    from dsl41.runner_journal import open_reader

    store = open_reader(run_root)
    try:
        snapshot = store.latest_snapshot()
        assert snapshot is not None
    finally:
        store.close()

    async def restart() -> None:
        engine = await _resume(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _spawned(run_root, "j", n=2)
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None and (view["run_id"], view["n"]) == (step["attempt"], 2)
        assert engine.attempts.knows(step["attempt"]) and not engine.attempts.knows(first)
        await engine.request_stop()
        await _finish(engine, loop)

    asyncio.run(restart())
    replacement = _kinds(run_root, "dispatch")[1]
    assert (replacement["attempt"], replacement["ordinal"]) == (step["attempt"], 2)
    # the same invocation; each attempt's dispatch mints its own process cookie
    cookies = {"DSL41_ATTEMPT", "DSL41_COOKIE", "AUTORUN", "DSL41_RUN"}
    assert {
        k: v
        for k, v in replacement["env"].items()
        if k not in {"DSL41_COOKIE", "DSL41_RUN", "AUTORUN"}
    } == {k: v for k, v in step["env"].items() if k not in {"DSL41_RUN", "AUTORUN"}}
    assert {k: v for k, v in replacement["env"].items() if k not in cookies} == {
        k: v for k, v in dispatch["env"].items() if k not in cookies
    }
    for record in (dispatch, replacement):
        assert record["env"]["DSL41_COOKIE"].endswith("." + record["attempt"])
    assert replacement["spool"] == str(run_root / "runs" / "j.1" / "2")
    spawn = (run_root / "runs" / "j.1" / "2" / "spawn.json").read_text()
    assert step["attempt"] in spawn


# ------------------------------------------------------------------- the control verb


def test_engine_stop_over_the_socket_drains_and_shows_the_attempt(
    tmp_path: Path, short_root: Path
) -> None:
    """`{"cmd": "engine_stop"}` is the drain's door on the socket: `status` shows the stopping
    attempt beside the job, the answer is the state the step left, and the engine exits."""
    from dsl41.runner_control import ControlClient, ControlServer

    run_root = short_root / "run"
    armed = _armed(tmp_path, "stubborn")
    command = _script(tmp_path, "stubborn", f"trap '' TERM\ntouch {armed}\nsleep 30\n")
    slow = EngineSettings(grace_term_s=1.0, grace_kill_s=1.0)

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        engine = _start(run_root, _jil({"j": command}), settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        server = ControlServer(engine, run_root / "control.sock")
        await server.start()
        client = ControlClient(run_root / "control.sock")
        try:
            _start_jobs(engine, "j")
            await _spawned(run_root, "j")
            await _until(armed.exists)
            await _until(lambda: engine.attempt_view("j") is not None)
            answer = await client.request({"cmd": "engine_stop", "v": 5})
            status = await client.request({"cmd": "status", "job": "j", "v": 5})
        finally:
            await client.close()
        await _finish(engine, loop)
        await server.close()
        return answer, status

    answer, status = asyncio.run(scenario())
    assert (answer["ok"], answer["engine"]) == (True, "DRAINING")
    row = status["jobs"]["j"]
    assert (row["attempt"]["state"], row["attempt"]["cause"]) == ("STOPPING", "engine_stop")
    assert _engine_events(run_root)[-2:] == ["clean_shutdown", "snapshot"]


def test_engine_stop_that_the_loop_does_not_take_is_an_unknown_outcome(tmp_path: Path) -> None:
    from dsl41.runner_control import ControlServer

    async def scenario() -> dict[str, Any]:
        engine = _start(tmp_path / "run", _jil({"j": "true"}))
        server = ControlServer(engine, tmp_path / "run" / "control.sock")
        server.DECISION_TIMEOUT_S = 0.05
        answer = await server._dispatch({"cmd": "engine_stop"})  # no loop is running
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return answer

    answer = asyncio.run(scenario())
    assert (answer["ok"], answer["code"]) == (False, "decision_timeout")


# ------------------------------------------------------------------- the rows a launch reaches


def test_a_stop_during_the_restart_records_shutdown_during_startup(tmp_path: Path) -> None:
    """engine_lifecycle.06: SIGTERM (the handler's `request_stop`) while a restart recovers is
    STARTING + stop_requested. The engine records `shutdown_during_startup`, takes no snapshot,
    launches nothing it owed, and exits 0."""
    run_root = tmp_path / "run"
    text = _jil({"j": "sleep 30"})

    async def first() -> None:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        await engine.request_stop()  # the rerun waits for the restart
        await _finish(engine, loop)

    asyncio.run(first())

    async def restart() -> Engine:
        engine = await _resume(run_root, text)
        assert engine.lifecycle.state == "STARTING"
        state = engine.request_stop()  # before the loop's first turn: the recovery is pending
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        assert await state == "STOPPED"
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(restart())
    assert (engine.exit_code, engine.leaving_record) == (0, "shutdown_during_startup")
    assert _engine_events(run_root)[-1] == "shutdown_during_startup"
    assert len(_kinds(run_root, "dispatch")) == 1  # the owed rerun was never launched


def test_a_wrapper_whose_command_cannot_start_records_before_any_spawn(tmp_path: Path) -> None:
    """attempt.11: the wrapper cannot launch the command (its stdin file is missing), so it
    writes `status.json` with `spawn_failed` and no `spawn.json`: SPAWNING + exit_recorded. The
    outcome is `spawn_failed`, and the job is FAILURE `wrapper_spawn_failed`."""
    run_root = tmp_path / "run"
    text = _jil({"j": "true"}, f"std_in_file: {tmp_path / 'missing'}\n")

    async def scenario() -> Engine:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _until(lambda: engine.oracle.store.job["j"].status == "FAILURE")
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(scenario())
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["status"]["wrapper_outcome"]) == (
        "spawn_failed",
        "spawn_failed",
    )
    assert not (run_root / "runs" / "j.1" / "1" / "spawn.json").exists()
    assert engine.oracle.store.job["j"].status == "FAILURE"


@pytest.mark.parametrize(
    "stopped", ["no", "drain", "killed"], ids=["running", "stopping", "killed"]
)
def test_a_wrapper_the_engine_cannot_start_is_a_failed_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: str
) -> None:
    """attempt.02 and attempt.10: the engine cannot start the wrapper (an EMFILE-class failure,
    stood in by the spawn call). With no stop it is SPAWNING + spawn_failed; with a drain that
    landed while the launch was failing it is STOPPING + spawn_failed. Either way nothing
    launched, the job is FAILURE `wrapper_spawn_failed`, and a drain settles clean. A KILLJOB
    while the launch fails holds the attempt STOPPING until the launch's end, which is its
    outcome: there is no timer to end it first (DL-576). The KILLJOB's TERMINATED stands."""
    run_root = tmp_path / "run"
    release = asyncio.Event()

    async def failing_spawn(*_: Any, **__: Any) -> Any:
        await release.wait()
        raise OSError(24, "Too many open files")

    async def scenario() -> Engine:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_spawn)
        engine = _start(run_root, _jil({"j": "sleep 30"}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None
        if stopped == "drain":
            assert await engine.request_stop() == "DRAINING"
            view = engine.attempt_view("j")
            assert view is not None and view["state"] == "STOPPING"
        if stopped == "killed":
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
            run_id = str(view["run_id"])
            await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
            await asyncio.sleep(0.2)
            assert engine.attempts.state(run_id) == "STOPPING"  # no timer ends it
            release.set()
            await _until(lambda: not engine.attempts.knows(run_id))
        else:
            release.set()
            await _until(lambda: engine.oracle.store.job["j"].status == "FAILURE")
        if stopped != "drain":
            await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(scenario())
    [ended] = _kinds(run_root, "outcome")
    assert engine.leaving_record == "clean_shutdown"
    if stopped == "killed":
        assert (ended["outcome"], ended["status"]["error"]) == (
            "spawn_failed",
            "wrapper spawn failed: [Errno 24] Too many open files",
        )
        assert engine.oracle.store.job["j"].status == "TERMINATED"
        return
    assert (ended["outcome"], ended["status"]["error"]) == (
        "spawn_failed",
        "wrapper spawn failed: [Errno 24] Too many open files",
    )
    assert engine.oracle.store.job["j"].status == "FAILURE"


def _wrapper_stopped(pid: int) -> bool:
    import subprocess

    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return state.stdout.strip().startswith("T")


@pytest.mark.parametrize("then", ["continued", "killed", "killed_after_spawn"])
def test_a_stop_waits_for_the_wrapper_and_a_spawn_record_after_it_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """DL-576: the engine waits for the wrapper's exit and nothing else. The wrapper is frozen
    after it launched the command and before `spawn.json`; a terminal STATUS stops the attempt,
    which closes the pipe, and the attempt stays STOPPING while the wrapper is frozen.
    Continued, the wrapper writes `spawn.json` (the ignored attempt.09, which keeps the pid),
    finds the pipe closed and ends the command: `terminated / parent lost`, read as the stop's.
    Killed, before or after `spawn.json`, the wrapper is lost: the command, which carries the
    attempt's marker, is KILLed where the marker can be read, and the attempt is
    `unobservable` with its stop's cause. The plan is `none` either way: the oracle ended the
    run."""
    from dsl41.runner_wrapper import PAUSE_ENV

    run_root = tmp_path / "run"
    pidfile = tmp_path / "command.pid"
    command = _script(tmp_path, "named", f"echo $$ > {pidfile}\nexec sleep 30\n")
    monkeypatch.setenv(PAUSE_ENV, "post_spawn_pre_record,post_record")

    async def scenario() -> tuple[Engine, str, str]:
        engine = _start(run_root, _jil({"j": command}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None
        run_id = str(view["run_id"])
        launch = engine.attempt_facts(run_id).launch
        assert launch is not None
        await _until(lambda: launch.proc is not None and _wrapper_stopped(launch.proc.pid))
        assert launch.proc is not None
        wrapper = launch.proc.pid
        engine.inject(
            Event(
                at=engine.clock.now(), kind="STATUS", payload={"job": "j", "status": "TERMINATED"}
            )
        )
        await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
        # no timer ends a STOPPING attempt (the chart declares none): only the wrapper's exit
        state = engine.attempts.state(run_id)
        if then != "killed":
            # on to its second pause, post_record: spawn.json is written first
            os.kill(wrapper, signal.SIGCONT)
            await _until(lambda: (run_root / "runs" / "j.1" / "1" / "spawn.json").exists())
            await _until(lambda: _wrapper_stopped(wrapper))
        os.kill(wrapper, signal.SIGCONT if then == "continued" else signal.SIGKILL)
        await _until(lambda: not engine.attempts.knows(run_id))  # the wrapper is gone too
        await engine.request_stop()
        await _finish(engine, loop)
        return engine, run_id, state

    try:
        engine, run_id, state = asyncio.run(scenario())
        if then != "continued" and sys.platform.startswith("linux"):
            assert _survivor_gone(int(pidfile.read_text()))  # KILLed by its marker
    finally:
        if pidfile.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
    assert state == "STOPPING"
    [ended] = _kinds(run_root, "outcome")
    kind = "stopped" if then == "continued" else "unobservable"
    assert (ended["outcome"], ended["cause"]) == (kind, "oracle_kill")
    if then == "continued":
        assert (ended["status"]["wrapper_outcome"], ended["status"]["cause"]) == (
            "terminated",
            "parent lost",
        )
    assert [p["plan"] for p in _plans(run_root)] == ["none"]
    assert engine.oracle.store.job["j"].status == "TERMINATED"
    assert engine.attempts.late_records.get(run_id, []) == []


def test_an_empty_drain_answers_every_queued_request_before_it_stops(tmp_path: Path) -> None:
    """Astra N2: STOPPED is taken only once every queued request has its answer. A drain with
    nothing to settle reaches STOPPED in its own step; the SET_GLOBAL queued behind it is
    admitted with its durable `engine_draining` rejection, and a second stop is answered with
    the state (so the lifecycle meets STOPPED + stop_requested, an ignored event)."""
    run_root = tmp_path / "run"
    name = "EMEA_REC_GATE_C"

    async def scenario() -> tuple[str, Any, str]:
        engine = _start(run_root, _jil({"j": "true"}))
        first = engine.request_stop()
        event = Event(
            at=engine.clock.now(), kind="SET_GLOBAL", payload={"name": name, "value": "X"}
        )
        queued = engine.submit(event, Envelope(request_id="queued", expect={f"global:{name}": 0}))
        second = engine.request_stop()
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        answers = (await first, await queued, await second)
        await _finish(engine, loop)
        return answers

    first, queued, second = asyncio.run(scenario())
    assert (first, second) == ("STOPPED", "STOPPED")
    assert (queued.decision, queued.code) == ("rejected", "engine_draining")
    decisions = [b["request_id"] for b in _kinds(run_root, "decision")]
    assert "queued" in decisions
    assert _engine_events(run_root)[-2:] == ["clean_shutdown", "snapshot"]


def test_an_oracle_kill_is_never_relaunched_by_a_status_put_back(tmp_path: Path) -> None:
    """Opus 1: a KILLJOB stops the attempt with cause `oracle_kill`; an operator's
    CHANGE_STATUS back to RUNNING inside the ladder's window does not make its plan a rerun.
    The plan is `none`, and the command is launched once."""
    run_root = tmp_path / "run"
    ready = tmp_path / "ready"
    command = _script(
        tmp_path, "slow", f"trap 'sleep 1; exit 0' TERM\ntouch {ready}\nsleep 30 &\nwait $!\n"
    )

    async def scenario() -> Engine:
        engine = _start(run_root, _jil({"j": command}), signals=(15, 9))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _until(ready.exists)
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None
        run_id = str(view["run_id"])
        now = engine.clock.now()
        engine.inject(Event(at=now, kind="KILLJOB", payload={"job": "j"}))
        engine.inject(Event(at=now, kind="STATUS", payload={"job": "j", "status": "RUNNING"}))
        await _until(lambda: not engine.attempts.knows(run_id))
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(scenario())
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    assert [p["plan"] for p in _plans(run_root)] == ["none"]
    assert len(_kinds(run_root, "dispatch")) == 1
    assert engine.oracle.store.job["j"].status == "RUNNING"  # the operator's word stands


def test_an_exit_the_drain_caused_stays_stopped_across_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus 2: the engine dies after the drain's TERM made `j` exit 3 and before it read the
    record. The restart adopts every attempt the `draining` record names with its stop, cause
    `engine_stop`, so the exit is `stopped` and `j` reruns; its exit code never reaches the
    oracle, and `k`, conditioned on `failure(j)`, never starts."""
    from dsl41.runner_stops import Observer

    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "trapper")
    trapper = _script(
        tmp_path, "trapper", f"trap 'exit 3' TERM\ntouch {armed}\nsleep 30 &\nwait $!\n"
    )
    text = _jil({"j": trapper}) + _jil({"k": "true"}, "condition: f(j)\n")

    async def crash() -> None:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)
        await _until(lambda: engine.attempt_view("j") is not None)
        with monkeypatch.context() as blind:  # the engine never reads what the wrapper wrote
            blind.setattr(Observer, "status_recorded", lambda *_: None)
            blind.setattr(Observer, "wrapper_exited", lambda *_: None)
            await engine.request_stop()
            await _until(lambda: (run_root / "runs" / "j.1" / "1" / "status.json").exists())
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(crash())
    assert _engine_events(run_root) == ["started", "draining"]

    async def restart() -> Engine:
        engine = await _resume(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _until(engine.started.is_set)
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(restart())
    ended = _kinds(run_root, "outcome")[0]
    assert (ended["outcome"], ended["cause"], ended["status"]["observed"]["exit_code"]) == (
        "stopped",
        "engine_stop",
        3,
    )
    assert _plans(run_root)[0]["plan"] == "rerun"
    assert engine.oracle.store.job["k"].run_number == 0
    assert "drain_interrupted" in _engine_events(run_root)


def _survivor_gone(pid: int) -> bool:
    import subprocess
    import time

    for _ in range(100):
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        )
        if state.stdout.strip() in ("", "Z"):
            return True
        time.sleep(0.05)
    return False


def test_a_command_that_outlived_its_wrapper_is_stopped_at_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus R2-3: the wrapper is killed and the engine dies with it, while the command runs on.
    The restart finds `spawn.json` and no record: the attempt ended with the engine,
    `unobservable{engine_death}` (attempt.16), an interruption, so the idempotent job reruns
    (spec-restart §4). On Linux the start-up function ended the survivor, which carries the
    marker, before the engine served; elsewhere nothing reads the marker and it runs on
    (DL-580)."""
    from dsl41.runner_stops import Observer

    run_root = tmp_path / "run"
    pidfile = tmp_path / "command.pid"
    command = _script(tmp_path, "survivor", f"echo $$ > {pidfile}\nexec sleep 30\n")
    text = _jil({"j": command})

    async def crash() -> int:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(pidfile.exists)
        view = engine.attempt_view("j")
        assert view is not None
        launch = engine.attempt_facts(str(view["run_id"])).launch
        assert launch is not None and launch.proc is not None
        with monkeypatch.context() as blind:  # the dying engine never learns the wrapper went
            blind.setattr(Observer, "wrapper_exited", lambda *_: None)
            os.kill(launch.proc.pid, signal.SIGKILL)
            await launch.proc.wait()
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return int(pidfile.read_text())

    survivor = asyncio.run(crash())
    try:
        os.kill(survivor, 0)  # it outlived its wrapper and the engine

        async def restart() -> None:
            engine = await _resume(run_root, text)
            loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
            await _until(engine.started.is_set)
            await engine.request_stop()
            await _finish(engine, loop)

        asyncio.run(restart())
        if sys.platform.startswith("linux"):
            # the start-up function ended it, before this test's own cleanup below could
            assert _survivor_gone(survivor)
        else:
            assert not _survivor_gone_now(survivor)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(survivor, signal.SIGKILL)
    ended = _kinds(run_root, "outcome")[0]
    assert (ended["outcome"], ended["cause"]) == ("unobservable", "engine_death")
    assert _plans(run_root)[0]["plan"] == "rerun"


def test_an_unclean_shutdown_carries_each_attempt_s_stop_to_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R2-M2: the drain's TERM makes `j` exit 3, the engine does not see it, and a second
    stop ends the drain unclean. The shutdown record names `j`'s stop and its covering
    snapshot carries it in the open table, so the restart adopts `j` with `engine_stop`: the
    exit is `stopped`, and `k` (`f(j)`) never starts."""
    from dsl41.runner_stops import Observer

    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "trapper")
    trapper = _script(
        tmp_path, "trapper", f"trap 'exit 3' TERM\ntouch {armed}\nsleep 30 &\nwait $!\n"
    )
    text = _jil({"j": trapper}) + _jil({"k": "true"}, "condition: f(j)\n")

    async def unclean() -> Engine:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(armed.exists)
        await _until(lambda: engine.attempt_view("j") is not None)
        with monkeypatch.context() as blind:  # the engine never reads what the wrapper wrote
            blind.setattr(Observer, "status_recorded", lambda *_: None)
            blind.setattr(Observer, "wrapper_exited", lambda *_: None)
            await engine.request_stop()
            await _until(lambda: (run_root / "runs" / "j.1" / "1" / "status.json").exists())
            await engine.request_stop()  # the deadline is now
            await _finish(engine, loop)
        return engine

    engine = asyncio.run(unclean())
    assert engine.leaving_record == "unclean_shutdown"
    [record] = [b for b in _kinds(run_root, "engine") if b["event"] == "unclean_shutdown"]
    assert list(record["stops"].values()) == ["engine_stop"]

    async def restart() -> Engine:
        engine = await _resume(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _until(engine.started.is_set)
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    engine = asyncio.run(restart())
    first = _kinds(run_root, "outcome")[0]
    assert (first["outcome"], first["cause"], first["status"]["observed"]["exit_code"]) == (
        "stopped",
        "engine_stop",
        3,
    )
    assert engine.oracle.store.job["k"].run_number == 0
    assert "drain_interrupted" not in _engine_events(run_root)  # the drain did end, unclean


def test_a_record_during_the_ladder_never_cancels_the_closing_kill(tmp_path: Path) -> None:
    """Astra R2-M3, now the wrapper's: the shell leading the group exits 30 ms after its TERM,
    while a child that ignores TERM lives on. The wrapper's sequence goes on while the group has
    a live member and ends it with its KILL; only then does it record, so the drain records
    `clean_shutdown` with the group gone (DL-575, DL-576)."""
    run_root = tmp_path / "run"
    childfile = tmp_path / "child.pid"
    child_armed, leader_armed = _armed(tmp_path, "child"), _armed(tmp_path, "leader")
    body = (
        f"(trap '' TERM; touch {child_armed}; exec sleep 30) &\necho $! > {childfile}\n"
        f"trap 'sleep 0.03; exit 0' TERM\ntouch {leader_armed}\nwait\n"
    )
    command = _script(tmp_path, "leader", body)

    async def scenario() -> Engine:
        engine = _start(run_root, _jil({"j": command}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: childfile.exists() and childfile.read_text().endswith("\n"))
        await _until(lambda: engine.attempt_view("j") is not None)
        await _until(lambda: child_armed.exists() and leader_armed.exists())  # both trapped TERM
        await engine.request_stop()
        await _finish(engine, loop)
        return engine

    try:
        engine = asyncio.run(scenario())
        child = int(childfile.read_text())
        assert _survivor_gone(child)  # the wrapper's KILL reached it before the clean record
    finally:
        with contextlib.suppress(ProcessLookupError, ValueError):
            os.kill(int(childfile.read_text()), signal.SIGKILL)
    assert engine.leaving_record == "clean_shutdown"
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "engine_stop")


def _leader_and_stubborn_child(tmp_path: Path, children: Path, on_term: str = "exit 0") -> str:
    """A shell leading its group that ends on TERM, and a child that ignores TERM; each child's
    pid is appended to `children`."""
    body = f"(trap '' TERM; exec sleep 30) &\necho $! >> {children}\ntrap '{on_term}' TERM\nwait\n"
    return _script(tmp_path, "leader", body)


def _kill_all(children: Path) -> None:
    if children.exists():
        for line in children.read_text().split():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(line), signal.SIGKILL)


def test_an_attempt_whose_wrapper_does_not_exit_stays_stopping_and_holds_the_drain(
    tmp_path: Path,
) -> None:
    """DL-576: the engine waits for the wrapper's exit and nothing else. A wrapper that does
    not exit (frozen here, as a command stuck in the kernel past its KILL keeps it) holds its
    attempt in STOPPING, which `status` shows with the time its stop began, and the drain ends
    unclean naming it with its stop."""
    from dsl41.runner_control import attempt_note

    run_root = tmp_path / "run"
    text = _jil({"j": "sleep 30"})
    wrapper: list[int] = []

    async def scenario() -> tuple[Engine, str, dict[str, Any] | None]:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        view = engine.attempt_view("j")
        assert view is not None
        run_id = str(view["run_id"])
        launch = engine.attempt_facts(run_id).launch
        assert launch is not None and launch.proc is not None
        wrapper.append(launch.proc.pid)
        os.kill(launch.proc.pid, signal.SIGSTOP)
        await engine.request_stop()
        await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
        shown = engine.attempt_view("j")
        assert engine.attempts.state(run_id) == "STOPPING"
        await engine.request_stop()  # the deadline is now
        async with asyncio.timeout(TIMEOUT_S):
            await loop
        os.kill(launch.proc.pid, signal.SIGCONT)  # it runs its sequence and exits
        await _finish(engine, loop)
        return engine, run_id, shown

    try:
        engine, run_id, shown = asyncio.run(scenario())
    finally:
        for pid in wrapper:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)
    assert shown is not None and shown["state"] == "STOPPING" and shown["since"] is not None
    assert attempt_note({"attempt": shown}).startswith("STOPPING ")
    assert attempt_note({"attempt": shown}).endswith(" (engine_stop)")
    assert engine.leaving_record == "unclean_shutdown"
    [record] = [b for b in _kinds(run_root, "engine") if b["event"] == "unclean_shutdown"]
    assert record["unsettled"] == [run_id] and record["stops"] == {run_id: "engine_stop"}


@pytest.mark.parametrize(
    "selected",
    [
        (15, 9),
        pytest.param(
            (2, 9),
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"),
                reason="the leaderless survivor is ended by the start-up function on Linux only",
            ),
        ),
    ],
)
def test_an_oracle_kill_stays_the_cause_across_a_drain_and_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: tuple[int, ...], owned_processes
) -> None:
    """Astra R2-M2 reopened: the first stop an attempt took is its cause. A KILLJOB stops `j`,
    an operator puts its row back to RUNNING, a drain begins and the engine dies before it sees
    the exit. The `draining` record keeps `oracle_kill` for `j`, so the restart adopts it with
    that stop: plan `none`, no attempt 2."""
    from dsl41.runner_stops import Observer

    if selected == (2, 9):
        _crash_after_int(tmp_path)
        return
    run_root = tmp_path / "run"
    command = _script(tmp_path, "slow", "trap 'sleep 1; exit 0' TERM\nsleep 30 &\nwait $!\n")
    text = _jil({"j": command})
    slow = EngineSettings(grace_term_s=5.0, grace_kill_s=1.0)

    async def crash() -> None:
        engine = _start(run_root, text, settings=slow, signals=(15, 9))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        with monkeypatch.context() as blind:
            blind.setattr(Observer, "status_recorded", lambda *_: None)
            blind.setattr(Observer, "wrapper_exited", lambda *_: None)
            now = engine.clock.now()
            engine.inject(Event(at=now, kind="KILLJOB", payload={"job": "j"}))
            engine.inject(Event(at=now, kind="STATUS", payload={"job": "j", "status": "RUNNING"}))
            await _until(
                lambda: (
                    engine.oracle.store.job["j"].status == "RUNNING"
                    and len(_kinds(run_root, "decision")) >= 3
                )
            )
            await engine.request_stop()
            await _until(lambda: (run_root / "runs" / "j.1" / "1" / "status.json").exists())
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(crash())
    [draining] = [b for b in _kinds(run_root, "engine") if b["event"] == "draining"]
    assert list(draining["stops"].values()) == ["oracle_kill"]

    async def restart() -> None:
        engine = await _resume(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        await _until(engine.started.is_set)
        await engine.request_stop()
        await _finish(engine, loop)

    asyncio.run(restart())
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    assert [p["plan"] for p in _plans(run_root)] == ["none"]
    assert len(_kinds(run_root, "dispatch")) == 1


def test_a_new_run_waits_for_the_stop_of_the_run_before(tmp_path: Path) -> None:
    """Fable's round-6 ruling, now through the wrapper: a job's new run dispatches only when no
    attempt of it is unsettled. A KILLJOB stops a command that traps TERM; a STARTJOB decided
    while its wrapper runs the kill line's sequence is durable as `dispatch_pending`, and
    `status` says why and since when, in `query --brief` and in the TUI's attempt column. Run 2
    launches once, after run 1's plan (DL-576)."""
    from dsl41.display_time import format_local_at
    from dsl41.runner_control import attempt_note, status_label
    from dsl41.runner_stops import STOP_IN_PROGRESS

    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "slow")
    command = _script(
        tmp_path, "slow", f"trap 'sleep 1; exit 0' TERM\ntouch {armed}\nsleep 30 &\nwait $!\n"
    )
    text = _jil({"j": command})
    slow = EngineSettings(grace_term_s=5.0, grace_kill_s=1.0)

    async def scenario() -> tuple[str, str, str, list[int]]:
        engine = _start(run_root, text, settings=slow, signals=(15, 9))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        await _until(armed.exists)  # the command has trapped TERM
        engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
        await _until(lambda: engine.blocked("j") is not None)
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
        await _until(lambda: len(_kinds(run_root, "dispatch_pending")) == 1)
        waiting = [b["run_number"] for b in _kinds(run_root, "dispatch")]
        view = engine.attempt_view("j")
        row = {"status": engine.oracle.store.job["j"].status, "attempt": view}
        label, column = status_label(row), attempt_note(row)
        assert view is not None and view["held"] and view["since"]
        began = format_local_at(view["since"])[11:]
        assert waiting == [1] and engine.blocked("j") is not None
        await _spawned(run_root, "j", run=2)
        await asyncio.sleep(0.2)
        await engine.request_stop()
        await _finish(engine, loop)
        return label, column, began, [b["run_number"] for b in _kinds(run_root, "dispatch")]

    label, column, began, dispatched = asyncio.run(scenario())
    assert column == f"held: {STOP_IN_PROGRESS} since {began}"
    assert label.endswith(f"({column})")
    assert dispatched == [1, 2]
    first = next(b["attempt"] for _, k, b in rows(run_root) if k == "dispatch")
    settled = next(
        seq
        for seq, k, b in rows(run_root)
        if k == "follow_up" and b.get("attempt") == first and b["event"] == "plan"
    )
    second = next(seq for seq, k, b in rows(run_root) if k == "dispatch" and b["run_number"] == 2)
    assert settled < second
    [pending] = [b for b in _kinds(run_root, "dispatch_pending") if b["event"] == "pending"]
    assert pending["run_number"] == 2
    ended = _kinds(run_root, "outcome")[0]
    assert (ended["status"]["wrapper_outcome"], ended["status"]["cause"]) == (
        "terminated",
        "kill requested",
    )


def test_a_restart_after_an_injected_inactive_waits_for_the_earlier_run_s_stop(
    tmp_path: Path,
) -> None:
    """DL-235 under the one guard: an injected INACTIVE leaves run 1 live in the shell, and a
    STARTJOB decides run 2. Run 1's attempt is stopped first (`oracle_kill`, its pipe closed:
    no KILLJOB names it); run 2 is durable as `dispatch_pending` while run 1's wrapper ends its
    command, and launches once run 1 has settled, its group gone."""
    from dsl41.runner_procid import group_may_have_live_member

    run_root = tmp_path / "run"
    armed = _armed(tmp_path, "slow")
    command = _script(
        tmp_path, "slow", f"trap 'sleep 1; exit 0' TERM\ntouch {armed}\nsleep 30 &\nwait $!\n"
    )
    text = _jil({"j": command})
    slow = EngineSettings(grace_term_s=5.0, grace_kill_s=1.0)

    async def scenario() -> tuple[list[int], bool, list[int]]:
        engine = _start(run_root, text, settings=slow)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        await _until(armed.exists)  # the command has trapped TERM
        spawn = json.loads((run_root / "runs" / "j.1" / "1" / "spawn.json").read_text())
        pgid = int(spawn["command_pgid"])
        now = engine.clock.now()
        engine.inject(Event(at=now, kind="STATUS", payload={"job": "j", "status": "INACTIVE"}))
        engine.inject(Event(at=now, kind="STARTJOB", payload={"job": "j"}))
        await _until(lambda: len(_kinds(run_root, "dispatch_pending")) == 1)
        waiting = [b["run_number"] for b in _kinds(run_root, "dispatch")]
        await _spawned(run_root, "j", run=2)
        old_gone = not group_may_have_live_member(pgid)
        await asyncio.sleep(0.2)
        await engine.request_stop()
        await _finish(engine, loop)
        return waiting, old_gone, [b["run_number"] for b in _kinds(run_root, "dispatch")]

    waiting, old_gone, dispatched = asyncio.run(scenario())
    assert waiting == [1] and old_gone and dispatched == [1, 2]
    ended = _kinds(run_root, "outcome")[0]
    assert (ended["run_number"], ended["outcome"], ended["cause"]) == (1, "stopped", "oracle_kill")
    assert ended["status"]["cause"] == "parent lost"
    first = next(b["attempt"] for _, k, b in rows(run_root) if k == "dispatch")
    settled = next(
        seq
        for seq, k, b in rows(run_root)
        if k == "follow_up" and b.get("attempt") == first and b["event"] == "plan"
    )
    second = next(seq for seq, k, b in rows(run_root) if k == "dispatch" and b["run_number"] == 2)
    assert settled < second


@pytest.mark.parametrize("stop", ["killjob", "inactive"])
def test_a_stop_before_the_spawn_is_observed_keeps_the_next_run_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """Astra R5-M1: the wrapper has launched the command, but the adapter has not yet seen
    `spawn.json` when a KILLJOB (or an injected INACTIVE and the next start's stop) lands. The
    spec line reached the wrapper long before, so the KILLJOB writes its `kill` line and the
    INACTIVE's stop closes the pipe (DL-576). Run 1's attempt is unsettled until its plan is
    done, so run 2 waits as `dispatch_pending` with `stop in progress`, and launches once run
    1 has settled, its command gone."""
    from dsl41 import runner_stops
    from dsl41.runner_control import status_label
    from dsl41.runner_stops import Observer

    run_root = tmp_path / "run"
    # the command takes a second to end on its stop's first signal, so run 2 waits visibly
    armed = _armed(tmp_path, "slow")
    command = _script(
        tmp_path,
        "slow",
        f"trap 'sleep 1; exit 0' INT TERM\ntouch {armed}\nsleep 30 &\nwait $!\n",
    )
    text = _jil({"j": command})
    spool = run_root / "runs" / "j.1" / "1"

    async def scenario() -> tuple[str, list[int], bool, list[int]]:
        engine = _start(run_root, text)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        with monkeypatch.context() as blind:
            blind.setattr(Observer, "spawn_recorded", lambda *_: None)  # not seen yet
            _start_jobs(engine, "j")
            await _spawned(run_root, "j")
            await _until(armed.exists)  # the trap is set; the spawn is still not observed
            spawn = json.loads((spool / "spawn.json").read_text())
            run_id = str(spawn["run_id"])
            assert engine.attempts.state(run_id) == "SPAWNING"
            now = engine.clock.now()
            if stop == "killjob":
                engine.inject(Event(at=now, kind="KILLJOB", payload={"job": "j"}))
            else:
                status = {"job": "j", "status": "INACTIVE"}
                engine.inject(Event(at=now, kind="STATUS", payload=status))
            engine.inject(Event(at=now, kind="STARTJOB", payload={"job": "j"}))
            await _until(lambda: len(_kinds(run_root, "dispatch_pending")) == 1)
        waiting = [b["run_number"] for b in _kinds(run_root, "dispatch")]
        row = {"status": engine.oracle.store.job["j"].status, "attempt": engine.attempt_view("j")}
        label = status_label(row)
        await _spawned(run_root, "j", run=2)
        gone = _survivor_gone(int(spawn["command_pid"]))
        await asyncio.sleep(0.2)
        await engine.request_stop()
        await _finish(engine, loop)
        return label, waiting, gone, [b["run_number"] for b in _kinds(run_root, "dispatch")]

    label, waiting, gone, dispatched = asyncio.run(scenario())
    assert waiting == [1] and gone and dispatched == [1, 2]
    status = json.loads((spool / "status.json").read_text())
    assert status["cause"] == ("kill requested" if stop == "killjob" else "parent lost")
    # INT leaves five seconds before the KILL; the closed pipe's grace ends before the trap
    observed = (
        {"outcome": "exited", "exit_code": 0}
        if stop == "killjob"
        else {"outcome": "signaled", "signal": signal.SIGKILL}
    )
    assert status["observed"] == observed
    assert f"(held: {runner_stops.STOP_IN_PROGRESS} since " in label
    first = _kinds(run_root, "outcome")[0]
    assert (first["run_number"], first["cause"]) == (1, "oracle_kill")
    settled = next(
        seq for seq, k, b in rows(run_root) if k == "follow_up" and b.get("event") == "plan"
    )
    second = next(seq for seq, k, b in rows(run_root) if k == "dispatch" and b["run_number"] == 2)
    assert settled < second


def test_a_killjob_before_spawn_json_writes_its_kill_line_to_the_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_processes
) -> None:
    """DL-576: a KILLJOB that lands after the spec line reached the wrapper and before
    `spawn.json` writes its `kill` line, the default list or the command's own, and leaves the
    pipe open. The wrapper, frozen after it launched the command, reads the line once resumed
    and runs that list on the command's group. A start decided meanwhile waits as
    `dispatch_pending` until the attempt settles."""
    from dsl41.runner_wrapper import PAUSE_ENV
    from test_kill_signals import signal_command

    async def scenario(directory: Path, override: bool) -> None:
        directory.mkdir()
        command, ready, log = signal_command(directory, exits=(2,))
        root = directory / "run"
        with monkeypatch.context() as paused:
            paused.setenv(PAUSE_ENV, "post_spawn_pre_record")
            engine = _start(root, _jil({"j": command}))
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            _start_jobs(engine, "j")
            await _until(ready.exists)
            run_id = engine.attempt_view("j")["run_id"]
            launch = engine.attempt_facts(run_id).launch
            wrapper = launch.proc.pid
            await _until(lambda: _wrapper_stopped(wrapper))
            engine.startup_env.pop(PAUSE_ENV)
            payload = {"job": "j", **({"kill_signals": [9]} if override else {})}
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload=payload))
            await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
            assert launch.lifeline is not None and not log.exists()
            assert engine.attempt_facts(run_id).kill_line == ((9,) if override else (2, 9))
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
            await _until(lambda: bool(_kinds(root, "dispatch_pending")))
            assert len(_kinds(root, "dispatch")) == 1
            os.kill(wrapper, signal.SIGCONT)
            await _spawned(root, "j", run=2)
            status = json.loads((root / "runs/j.1/1/status.json").read_text())
            assert (status["outcome"], status["cause"]) == ("terminated", "kill requested")
            if override:
                assert status["observed"] == {"outcome": "signaled", "signal": 9}
            else:
                assert status["observed"] == {"outcome": "exited", "exit_code": 0}
            assert (log.read_text().splitlines() if log.exists() else []) == (
                [] if override else ["2"]
            )
        finally:
            if wrapper is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)
            await _finish(engine, loop)

    async def cases() -> None:
        for override in (False, True):
            await scenario(tmp_path / f"case-{override}", override)

    asyncio.run(cases())


def test_a_killjob_twice_writes_one_kill_line_and_keeps_the_first_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-576: a second KILLJOB of a stopping attempt is ignored (attempt.08): one `kill` line
    reaches the wrapper, and the outcome keeps the first stop's cause."""
    from dsl41.runner_adapters import Launch

    run_root = tmp_path / "run"
    lines: list[dict[str, Any]] = []
    send = Launch.send

    def counted(self: Launch, line: dict[str, Any]) -> str | None:
        lines.append(dict(line))
        return send(self, line)

    monkeypatch.setattr(Launch, "send", counted)

    async def scenario() -> None:
        engine = _start(run_root, _jil({"j": "sleep 30"}), signals=(15, 9))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(lambda: engine.attempt_view("j") is not None)
        for _ in range(2):
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
        await _until(lambda: bool(_kinds(run_root, "outcome")))
        await engine.request_stop()
        await _finish(engine, loop)

    asyncio.run(scenario())
    assert lines == [{"kill": [15, 9]}]
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    assert ended["status"]["cause"] == "kill requested"


def test_a_pipeline_member_that_ignores_the_first_signal_gets_the_kill_five_seconds_later(
    tmp_path: Path,
) -> None:
    """DL-462, DL-575, DL-576: a KILLJOB's INT ends the pipeline's leader while a member that
    traps INT keeps the group alive. The wrapper's sequence goes on while the group has a live
    member and sends the KILL, which only the member's death shows; then it records `kill
    requested`. The member's trap witnesses the INT, so the INT came while it lived and the
    KILL ended it after. A drain asked meanwhile gives its deadline that sequence, `5(n-1)`
    seconds for the list of two. The five-second spacing itself is pinned on a controlled
    clock in `tests/test_wrapper_branches.py`."""
    import time

    run_root = tmp_path / "run"
    got, member = tmp_path / "got", tmp_path / "member.pid"
    spool = run_root / "runs/j.1/1"
    # the member is its own script, so `$$` is its pid, not the leader's
    member_script = tmp_path / "member.sh"
    member_script.write_text(
        f"trap 'echo 2 >> {got}' INT\necho $$ > {member}.tmp; mv {member}.tmp {member}\n"
        "while :; do sleep 0.05; done\n"
    )
    command = _script(tmp_path, "pipeline", f"/bin/sh {member_script} | cat\n")
    bounds: list[float] = []

    async def scenario() -> int:
        engine = _start(run_root, _jil({"j": command}), signals=(2, 9))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _spawned(run_root, "j")
        await _until(member.exists)  # written after the trap is set
        pid = int(member.read_text())
        assert pid != json.loads((spool / "spawn.json").read_text())["command_pid"]
        engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
        await _until(lambda: engine.attempt_view("j")["state"] == "STOPPING")
        before = time.monotonic()
        await engine.request_stop()
        after = time.monotonic()
        lifeline = engine.lifecycle.deadline
        assert lifeline is not None
        bounds.extend((lifeline - before, lifeline - after))
        await _until(lambda: bool(_kinds(run_root, "outcome")))
        await _finish(engine, loop)
        return pid

    pid = asyncio.run(scenario())
    assert got.read_text().splitlines() == ["2"]  # the INT, while the member lived
    assert _survivor_gone(pid)  # the KILL, after it
    # max(grace_term_s 0.5, 5 s of the kill line) + grace_kill_s 1 + the 5 s margin, from the
    # moment of the request, which lies between `before` and `after`
    assert bounds[0] >= 11.0 >= bounds[1]
    status = json.loads((spool / "status.json").read_text())
    assert status["cause"] == "kill requested"
    [ended] = _kinds(run_root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    assert ended["status"]["cause"] == "kill requested"


def test_a_helper_left_after_the_command_s_own_exit_is_not_signalled_and_the_next_run_starts(
    tmp_path: Path,
) -> None:
    """DL-576: nothing is looked for after an attempt ended. The command exits 0 and leaves a
    helper in its group that ignores TERM; the attempt completes at once, nothing signals the
    helper, and the job's next run starts beside it."""
    run_root = tmp_path / "run"
    helper = tmp_path / "helper.pid"
    command = _script(
        tmp_path,
        "leaves",
        f"sh -c 'trap \"\" TERM; echo $$ > {helper}.tmp; mv {helper}.tmp {helper}; exec sleep 30' &\n"
        f"while [ ! -s {helper} ]; do sleep 0.01; done\nexit 0\n",
    )

    async def scenario() -> int:
        engine = _start(run_root, _jil({"j": command}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        _start_jobs(engine, "j")
        await _until(lambda: engine.oracle.store.job["j"].status == "SUCCESS")
        pid = int(helper.read_text())
        helper.unlink()
        _start_jobs(engine, "j")
        await _spawned(run_root, "j", run=2)
        await _until(lambda: engine.oracle.store.job["j"].run_number == 2)
        assert not _survivor_gone_now(pid)  # still there, beside run 2
        await engine.request_stop()
        await _finish(engine, loop)
        return pid

    pids: list[int] = []
    try:
        pids.append(asyncio.run(scenario()))
        if helper.exists():
            pids.append(int(helper.read_text()))
    finally:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    first = _kinds(run_root, "outcome")[0]
    assert first["outcome"] == "natural" and "ladder" not in first
    assert [d["run_number"] for d in _kinds(run_root, "dispatch")] == [1, 2]


def _survivor_gone_now(pid: int) -> bool:
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return state.stdout.strip() in ("", "Z")


def _crash_after_int(tmp_path: Path) -> None:
    """DL-462, DL-576: a KILLJOB's `kill` line outlives the engine that wrote it. The wrapper
    sent INT, which ends the leader while a child traps it; the engine is torn down during the
    five seconds before the KILL, and its wrapper runs its sequence to the KILL all the same,
    then records `kill requested`. The restart reads that record as the KILLJOB's stop: plan
    `none`, no attempt 2."""
    root = tmp_path / "run"
    children = tmp_path / "children"
    received = tmp_path / "signals"
    ready = tmp_path / "ready"
    program = tmp_path / "tree.py"
    program.write_text(
        "import os, signal, subprocess, sys, time\nfrom pathlib import Path\n"
        "child = len(sys.argv) > 1\n"
        "def handler(sig, frame):\n"
        "    if not child: raise SystemExit(0)\n"
        f"    with Path({str(received)!r}).open('a') as f: f.write(str(sig)+'\\n')\n"
        "signal.signal(signal.SIGINT, handler)\n"
        "signal.signal(signal.SIGTERM, handler)\n"
        "if child:\n"
        f"    Path({str(children)!r}).write_text(str(os.getpid())+'\\n')\n"
        f"    Path({str(ready)!r}).write_text(str(os.getpid()))\n"
        "else: subprocess.Popen([sys.executable, __file__, 'child'])\n"
        "while True: time.sleep(0.01)\n"
    )
    text = _jil({"j": f"exec {sys.executable} {program}"})
    status = root / "runs/j.1/1/status.json"

    async def scenario() -> None:
        engine = _start(root, text)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            _start_jobs(engine, "j")
            await _until(ready.exists)
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
            await _until(received.exists)
            assert received.read_text().splitlines() == ["2"]
            await engine.request_stop()
        finally:
            loop.cancel()  # no shutdown record; the wrapper's KILL is still to come
            await asyncio.gather(loop, return_exceptions=True)
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()
        await _until(status.exists)
        engine = await _resume(root, text)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _until(engine.started.is_set)
        finally:
            await _finish(engine, loop)

    try:
        asyncio.run(scenario())
        assert _survivor_gone(int(children.read_text()))
    finally:
        _kill_all(children)
    assert received.read_text().splitlines() == ["2"]
    record = json.loads(status.read_text())
    assert (record["cause"], record["observed"]) == (
        "kill requested",
        {"outcome": "exited", "exit_code": 0},
    )
    [ended] = _kinds(root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    assert [p["plan"] for p in _plans(root)] == ["none"]
    assert len(_kinds(root, "dispatch")) == 1
