"""A stop while the wrapper's spec line is still in the engine's buffer (DL-359, DL-462, DL-575).

The wrapper launches only once it reads the spec line's newline, its last byte. The scenarios
run a real engine with a wrapper held before it reads (its `pre_read` pause), so part of the
line stays queued in the transport. Two sizes: a line that overfills the pipe's buffer by more
than the transport's high-water mark, so `drain` waits, and one that overfills it by less, so
`drain` returns and the launch watches the spool with the tail still queued. Every stop in
that window kills and reaps the wrapper at once: nothing of the command runs, no stop waits
for a grace, and the attempt ends by its stop, not as a failed spawn.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_engine_stops import (
    _finish,
    _jil,
    _kinds,
    _plans,
    _start,
    _start_jobs,
    _until,
    _wrapper_stopped,
)

from dsl41 import runner_adapters
from dsl41.engine_charts import UPDATE_STOP
from dsl41.oracle_state import Event
from dsl41.runner_adapters import LocalCommandAdapter
from dsl41.runner_wrapper import PAUSE_ENV

if not sys.platform.startswith(("linux", "darwin")):  # pragma: no cover
    pytest.skip("lifecycle tier is POSIX-only", allow_module_level=True)

#: what a stop in the window may take: the kill and the reap, never the wrapper's grace plus
#: the adapter's margin (5.5 s with the scenarios' 0.5 s grace)
PROMPT_S = 3.0
#: the transport's high-water mark, under which `drain` returns with bytes still queued
HIGH_WATER = 65_536


def _pipe_capacity() -> int:
    """What one write into a fresh pipe with no reader takes: the first write of the spec."""
    read_end, write_end = os.pipe()
    try:
        os.set_blocking(write_end, False)
        return os.write(write_end, b"x" * (1 << 20))
    finally:
        os.close(read_end)
        os.close(write_end)


def _padded(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    """Make every spec line about `size` bytes long, through the invocation's `env`, in values
    under Linux's limit on one environment string."""
    pad = {f"DSL41_TEST_PAD_{n}": "x" * (size // 4) for n in range(4)}
    build = runner_adapters._build_run_spec

    def big(*args: Any, **kwargs: Any) -> tuple[Path, dict[str, Any]]:
        run_dir, spec = build(*args, **kwargs)
        spec["env"] = {**spec.get("env", {}), **pad}
        return run_dir, spec

    monkeypatch.setattr(runner_adapters, "_build_run_spec", big)


#: each stop's outcome, plan and job status: a stop, never a failed spawn. A KILLJOB is the
#: oracle's own end; an update's stop and an engine stop leave the interruption rule's rerun.
EXPECTED = {
    "killjob": ("oracle_kill", "none", "TERMINATED"),
    "killjob_selected": ("oracle_kill", "none", "TERMINATED"),
    "update_stop": (UPDATE_STOP, "rerun", "RUNNING"),
    "engine_stop": ("engine_stop", "rerun", "RUNNING"),
}


@pytest.mark.parametrize("size", ["over_high_water", "tail"])
@pytest.mark.parametrize(
    "stop", ["killjob", "killjob_selected", "update_stop", "engine_stop", "engine_stop_twice"]
)
def test_a_stop_while_the_spec_line_is_queued_kills_the_wrapper_unlaunched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str, size: str
) -> None:
    """A KILLJOB (its kill list keeps the lifeline open once the line is delivered), a KILLJOB
    with its own list, an update's stop, an engine stop and an engine stop sent twice, each
    while part of the spec line is queued: the wrapper is killed and reaped at once, the
    command never runs, and no `spawn.json` exists. The attempt ends by its stop: `unobservable`
    with the stop's cause and the plan the stop gives. Sent twice, the engine stop ends the
    engine within the same bound and fails no job."""
    root = tmp_path / "run"
    marker = tmp_path / "ran"
    capacity = _pipe_capacity()
    _padded(monkeypatch, 4 * HIGH_WATER if size == "over_high_water" else capacity + 32_768)
    watching: list[bool] = []
    watch = LocalCommandAdapter._watch

    async def watched(self: LocalCommandAdapter, *args: Any) -> None:
        watching.append(True)  # `drain` returned
        await watch(self, *args)

    monkeypatch.setattr(LocalCommandAdapter, "_watch", watched)

    async def scenario() -> None:
        with monkeypatch.context() as paused:
            paused.setenv(PAUSE_ENV, "pre_read")
            engine = _start(root, _jil({"j": f"touch {marker}; exec sleep 30"}))
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            _start_jobs(engine, "j")
            await _until(lambda: engine.attempt_view("j") is not None)
            view = engine.attempt_view("j")
            assert view is not None
            run_id = str(view["run_id"])
            launch = engine.attempt_facts(run_id).launch
            assert launch is not None
            await _until(lambda: launch.spec_written)
            wrapper = launch.proc
            assert wrapper is not None and launch.lifeline is not None
            await _until(lambda: _wrapper_stopped(wrapper.pid))
            queued = launch.lifeline.transport.get_write_buffer_size()
            if size == "tail":
                await _until(lambda: bool(watching))
                assert 0 < queued <= HIGH_WATER
            else:
                assert queued > HIGH_WATER and not watching
            assert not launch.spec_sent
            start = time.monotonic()
            if stop.startswith("killjob"):
                payload = {"job": "j", **({"kill_signals": [9]} if stop.endswith("ed") else {})}
                engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload=payload))
            elif stop == "update_stop":
                engine.attempts.stop(run_id, UPDATE_STOP)
            elif stop == "engine_stop":
                engine.request_stop()
            else:
                first, second = engine.request_stop(), engine.request_stop()
            await asyncio.wait_for(wrapper.wait(), PROMPT_S)
            assert wrapper.returncode == -signal.SIGKILL
            if stop.startswith("engine_stop"):
                await asyncio.wait_for(asyncio.shield(loop), PROMPT_S)
            else:
                await _until(lambda: not engine.attempts.knows(run_id))
            assert time.monotonic() - start < PROMPT_S
            outcomes = [o for o in _kinds(root, "outcome") if o["run_number"] == 1]
            assert all(o["outcome"] != "spawn_failed" for o in outcomes)
            assert engine.oracle.store.job["j"].status != "FAILURE"
            if stop == "engine_stop_twice":
                # the second stop's deadline can end the engine before the wrapper's exit is
                # read; then the restart, not this engine, ends the attempt. An outcome this
                # engine records is the stop's, as for a single engine stop
                assert first.done() and second.done()
                assert len(outcomes) <= 1
                if not outcomes:
                    assert "unclean_shutdown" in [b["event"] for b in _kinds(root, "engine")]
                    return
            cause, plan, status = EXPECTED[stop.removesuffix("_twice")]
            first_outcome = outcomes[0]
            assert (first_outcome["outcome"], first_outcome["cause"]) == ("unobservable", cause)
            assert first_outcome["status"] == {}  # no record: the wrapper launched nothing
            assert _plans(root)[0]["plan"] == plan
            assert engine.oracle.store.job["j"].status == status
        finally:
            if wrapper is not None and wrapper.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper.pid, signal.SIGKILL)
            await _finish(engine, loop)

    asyncio.run(scenario())
    assert not marker.exists()
    assert not (root / "runs" / "j.1" / "1" / "spawn.json").exists()


def test_a_real_update_while_the_spec_tail_is_queued_runs_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real update, through the engine's own admission, changes a job whose wrapper is held
    before its read with the tail of its spec line queued (DL-575). The update's stop kills and
    reaps that wrapper, so the old command never runs; the update applies, and the replacement
    attempt runs the new definition to its end."""
    from test_update_wiring import Estate, _applied, _configs, _plan, _update
    from test_update_wiring import _jil as _update_jil
    from test_update_wiring import _start as _start_update
    from test_update_wiring import _start_jobs as _force_start

    old, new = tmp_path / "old", tmp_path / "new"
    estate = Estate(tmp_path, _update_jil({"j": f"touch {old}; exec sleep 30"}))
    root = tmp_path / "run"
    _padded(monkeypatch, _pipe_capacity() + 32_768)
    watching: list[bool] = []
    watch = LocalCommandAdapter._watch

    async def watched(self: LocalCommandAdapter, *args: Any) -> None:
        watching.append(True)  # `drain` returned
        await watch(self, *args)

    monkeypatch.setattr(LocalCommandAdapter, "_watch", watched)

    async def scenario() -> dict[str, Any]:
        with monkeypatch.context() as paused:
            paused.setenv(PAUSE_ENV, "pre_read")
            engine = _start_update(root, estate)
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            _force_start(engine, "j")
            await _until(lambda: engine.attempt_view("j") is not None)
            view = engine.attempt_view("j")
            assert view is not None
            launch = engine.attempt_facts(str(view["run_id"])).launch
            assert launch is not None
            await _until(lambda: launch.spec_written and bool(watching))
            wrapper = launch.proc
            assert wrapper is not None and launch.lifeline is not None
            await _until(lambda: _wrapper_stopped(wrapper.pid))
            assert 0 < launch.lifeline.transport.get_write_buffer_size() <= HIGH_WATER
            engine.startup_env.pop(PAUSE_ENV)  # the replacement's wrapper is not held
            estate.write(_update_jil({"j": f"touch {new}; exit 0"}))
            body = await _applied(await _update(engine, _plan(engine, estate)))
            await asyncio.wait_for(wrapper.wait(), PROMPT_S)
            assert wrapper.returncode == -signal.SIGKILL
            await _until(lambda: engine.oracle.store.job["j"].status == "SUCCESS")
            return body
        finally:
            if wrapper is not None and wrapper.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper.pid, signal.SIGKILL)
            await _finish(engine, loop)

    body = asyncio.run(scenario())
    assert (body["rev"], body["changed"], body["stopped"]) == (2, ["j"], [["j", "rerun"]])
    assert [c for c in _configs(root) if c["event"] == "applied" and "token" in c] == [body]
    first, second = [o for o in _kinds(root, "outcome") if o["job"] == "j"][:2]
    assert (first["outcome"], first["cause"], first["status"]) == (
        "unobservable",
        UPDATE_STOP,
        {},
    )
    assert (second["outcome"], second["status"]["exit_code"]) == ("natural", 0)
    assert [p["plan"] for p in _plans(root) if p["job"] == "j"][:2] == ["rerun", "complete"]
    assert new.exists() and not old.exists()
    assert not (root / "runs" / "j.1" / "1" / "spawn.json").exists()
    assert (root / "runs" / "j.1" / "2" / "spawn.json").exists()
