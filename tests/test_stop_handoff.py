"""The hand-off at the end of a stop (DL-576): a stop ends when the attempt's wrapper has exited
and its record, or the absence of one, was read. What waits for the stop, an update's stop set
above all, is told once, at that end; nothing is read after it and no timer is left.

The scenarios drive the engine on the virtual clock with stand-in attempts: the wrapper's
record or its exit is posted to the attempt tier as the adapter reports it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from test_engine_stops_cookie import RUN_ID, SPAWN, _Procs
from test_update_atomic import _downs, _queued, _stopping
from test_update_settlement import SIGNALED, _close, _engine, _jil, _kinds

from dsl41.engine_charts import UPDATE_STOP


def _replacements(tmp_path: Any, job: str = "j") -> list[int]:
    """The ordinals above 1 dispatched for `job`: the replacements of its first attempt."""
    return [
        d["ordinal"] for d in _kinds(tmp_path, "dispatch") if d["job"] == job and d["ordinal"] > 1
    ]


@pytest.mark.parametrize("end", ["record", "no_record"])
def test_a_stop_set_attempt_is_down_once_at_the_end_of_its_wrapper(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    """DL-576 rule 7: an update's stop set waits for each attempt's end as rule 3 defines it,
    told once. The stop asks the wrapper and nothing is queued; the wrapper's record, or its
    exit with none, ends the attempt, the member goes down once, the update applies, and the
    idempotent job is replaced."""
    _Procs(monkeypatch)
    downs = _downs(monkeypatch)
    seen: list[object] = []

    async def scenario() -> None:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            await _stopping(engine, tmp_path)
            assert engine.attempts.state(RUN_ID) == "STOPPING"
            seen.append((engine.update.stopping, _queued(engine), list(downs)))
            if end == "record":
                engine.attempts.status_recorded(RUN_ID, SIGNALED)
            else:
                engine.attempts.wrapper_exited(RUN_ID, SPAWN)
            seen.append(list(downs) + [name for name, _ in _queued(engine)])
            await engine.run_until_quiescent(engine.clock.now())
            seen.append((engine.update.stopping, list(downs)))
            await engine.shutdown()
        finally:
            _close(engine)

    asyncio.run(scenario())
    assert seen[0] == (True, [], [])
    assert seen[1] == ["update_exit"]
    assert seen[2] == (False, ["j"])
    [ended] = [o for o in _kinds(tmp_path, "outcome") if o["attempt"] == RUN_ID]
    kind = "stopped" if end == "record" else "unobservable"
    assert (ended["outcome"], ended["cause"]) == (kind, UPDATE_STOP)
    assert _replacements(tmp_path) == [2]


def test_the_engine_shutdown_waits_for_no_stop_and_leaves_no_timer(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-576: the engine has no ladder, no record timeout and no held poll. A shutdown while
    an attempt is STOPPING returns once its tasks are collected, and no timer is armed after
    it; the attempt is left to the restart."""
    _Procs(monkeypatch)

    async def scenario() -> tuple[str, object]:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            await _stopping(engine, tmp_path)
            state = engine.attempts.state(RUN_ID)
            await asyncio.wait_for(engine.shutdown(), 5)
            return state, engine.stops._deadline
        finally:
            _close(engine)

    assert asyncio.run(scenario()) == ("STOPPING", None)
    assert [o for o in _kinds(tmp_path, "outcome") if o["attempt"] == RUN_ID] == []
