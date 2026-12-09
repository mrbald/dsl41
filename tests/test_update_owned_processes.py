"""An update stops every process the engine owns for the jobs it names, whatever the job's row
says and whichever run the process belongs to, and applies only once each stop has ended
(DL-525, DL-522): a changed job an operator set INACTIVE while its command runs (DL-235), and a
changed job whose earlier run is still being stopped while its row has opened a newer run. A
stop ends when the attempt's wrapper has exited and its record was read (DL-576). A restart
while the update waits keeps waiting for the same attempt.

The scenarios run on the virtual clock with `test_engine_stops_cookie`'s process stand-ins. The
harness's adapter task for the job is the observed attempt's wrapper: the engine's own kills
reach the attempt through it, and it records and exits when the test says so (`_observed`).
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from store_surgery import rows
from test_engine_stops_cookie import PGID, SPAWN, T0, _Procs
from test_update_atomic import _applications, _downs, _resume
from test_update_settlement import SIGNALED, _close, _engine, _estate, _jil, _plan, _request

from dsl41 import runner_procid
from dsl41.oracle_state import Event
from dsl41.reload_update import Admitted
from dsl41.runner import Engine
from dsl41.runner_attempts import ORACLE_KILL
from dsl41.runner_stops import AttemptFacts

#: a job's status set by an operator while its command runs (DL-235)
INACTIVE: dict[str, object] = {"job": "j", "status": "INACTIVE"}
#: the inputs that open `j`'s run 2 while run 1 runs on behind an INACTIVE row (DL-235)
NEWER_RUN = (
    Event(at=T0, kind="STATUS", payload=INACTIVE),
    Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}),
)
KILLJOB = (Event(at=T0, kind="KILLJOB", payload={"job": "j"}),)


def _observed(
    engine: Engine, job: str, pgid: int, *, wrapper: bool = True
) -> tuple[str, asyncio.Task[None] | None]:
    """Take over the engine's own dispatch of `job`'s run 1 as the live engine observes it: its
    spool holds `spawn.json` naming group `pgid`, and the attempt tier holds it RUNNING. With
    `wrapper`, the harness's adapter task, which the engine holds under the attempt's run id,
    is the attempt's wrapper: an oracle kill stops the attempt and moves the task to reaping,
    and the task exits when the test cancels it. Without, the task is collected now and the
    engine holds no task of `job`. Answers the run id and the wrapper task."""
    assert engine.journal is not None
    [(attempt, open_)] = [(a, o) for a, o in engine.journal.open.attempts.items() if o.job == job]
    assert open_.spool is not None
    spool = Path(open_.spool)
    spool.mkdir(parents=True, exist_ok=True)
    spawn = {**SPAWN, "run_id": attempt, "job": job, "command_pgid": pgid, "command_pid": pgid}
    spawn["boot_id"] = runner_procid.current_boot_id()
    (spool / "spawn.json").write_text(json.dumps(spawn))
    live = engine._live[job]
    assert live.attempt == attempt
    task: asyncio.Task[None] | None = live.task
    if wrapper:
        engine._observed_tasks[id(live.task)] = attempt
    else:
        del engine._live[job]
        live.task.cancel()
        engine._reaping.append(live.task)
        task = None
    env = {**open_.env, "DSL41_COOKIE": runner_procid.cookie("inst", attempt)}
    engine.adopt_attempt(AttemptFacts(attempt, job, 1, 1, spool, env))
    engine._restored.discard(attempt)  # dispatched by this engine, not found by a restart
    engine.stops.scan_available = True
    engine.attempts.spawn_recorded(attempt, spawn)
    return attempt, task


async def _stopping(engine: Engine, attempt: str) -> None:
    """Wait until the attempt took its stop; a stop that never comes fails."""
    async with asyncio.timeout(30):
        while engine.attempts.state(attempt) != "STOPPING":
            await asyncio.sleep(0)


async def _killed_by_the_engine(
    engine: Engine, attempt: str, wrapper: asyncio.Task[None] | None, events: tuple[Event, ...]
) -> None:
    """Feed `events`, whose input makes the engine stop run 1 as an oracle kill through its
    wrapper; the loop settles once the harness's wrapper task is gone. No record is posted, so
    the attempt stays STOPPING: its wrapper has not reported its end (DL-576)."""
    assert wrapper is not None
    for event in events:
        engine.inject(event)
    loop = asyncio.ensure_future(engine.run_until_quiescent(T0))
    await _stopping(engine, attempt)
    assert engine.stop_cause(attempt) == ORACLE_KILL
    wrapper.cancel()
    async with asyncio.timeout(30):
        await loop


def _journal(tmp_path: Path) -> list[tuple[str, dict[str, Any]]]:
    return [(kind, body) for _, kind, body in rows(tmp_path / "run")]


def _intent_and_applied(journal: list[tuple[str, dict[str, Any]]]) -> tuple[int, int]:
    """The index of the update's `config intent` and of its `config applied`."""
    [intent] = [
        i for i, (k, b) in enumerate(journal) if (k, b.get("event")) == ("config", "intent")
    ]
    [applied] = [
        i
        for i, (k, b) in enumerate(journal)
        if (k, b.get("event")) == ("config", "applied") and "token" in b
    ]
    return intent, applied


def _dispatches(journal: list[tuple[str, dict[str, Any]]], since: int) -> list[tuple[int, int]]:
    """Each dispatch of `j` from index `since` on: (run number, rev)."""
    return [
        (b["run_number"], b["rev"])
        for k, b in journal[since:]
        if k == "dispatch" and b["job"] == "j"
    ]


def _event_index(journal: list[tuple[str, dict[str, Any]]], kind: str, attempt: str) -> int:
    """The index of the attempt's one `outcome`."""
    [found] = [
        i
        for i, (k, b) in enumerate(journal)
        if b.get("attempt") == attempt
        and (k == kind if kind == "outcome" else b.get("event") == kind)
    ]
    return found


async def _crash(engine: Engine) -> None:
    """The engine dies: its tasks end with nothing recorded, and no shutdown record is
    written."""
    for live in list(engine._live.values()):
        live.task.cancel()
    engine.stops.cancel_all()
    await engine.shutdown()
    _close(engine)


def test_a_changed_job_set_inactive_while_its_command_runs_is_stopped_before_the_update_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-525, DL-235: an operator's INACTIVE leaves `j`'s command running while its row is not
    live. An update that changes `j` stops that process and waits for its wrapper's record and
    exit; it applies once, at that end (DL-576). The run is not rerun: its row is not live, so
    the interruption rule gives `none`, which `config applied` names."""
    _Procs(monkeypatch)
    downs = _downs(monkeypatch)
    seen: list[object] = []

    async def scenario() -> None:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}))
            await engine.run_until_quiescent(T0)
            attempt, wrapper = _observed(engine, "j", PGID)
            assert wrapper is not None
            engine.inject(Event(at=T0, kind="STATUS", payload=INACTIVE))
            await engine.run_until_quiescent(T0)
            inactive_revision = engine.oracle.store.job["j"].state_rev
            seen.append((engine.oracle.store.job["j"].status, engine.attempts.state(attempt)))
            _estate(tmp_path, _jil({"j": "sleep 31"}))
            answer = await _request(engine, _plan(engine, tmp_path))
            assert isinstance(answer.decision, Admitted)
            seen.append((answer.decision.stop_set, engine.update.stopping, engine.config_rev))
            await _stopping(engine, attempt)
            stopped = engine.oracle.store.job["j"]
            assert stopped.state_rev == inactive_revision and not stopped.stop_waiting
            seen.append(engine.stop_cause(attempt))
            engine.attempts.status_recorded(attempt, SIGNALED)
            wrapper.cancel()
            await engine.run_until_quiescent(T0)
            seen.append((engine.update.stopping, engine.config_rev, list(downs)))
            seen.append(attempt)
        finally:
            engine.stops.cancel_all()
            await engine.shutdown()
            _close(engine)

    asyncio.run(scenario())
    attempt = str(seen.pop())
    assert seen == [
        ("INACTIVE", "RUNNING"),
        (("j",), True, 1),
        "update_stop",
        (False, 2, ["j"]),
    ]
    assert downs == ["j"]
    [applied] = _applications(tmp_path)
    assert applied["stopped"] == [["j", "none"]]
    journal = _journal(tmp_path)
    intent, at = _intent_and_applied(journal)
    assert journal[intent][1]["stop"] == [
        {
            "job": "j",
            "run_number": 1,
            "attempt": attempt,
            "cause": "update_stop",
            "protects_stop": True,
        }
    ]
    ended = journal[_event_index(journal, "outcome", attempt)][1]
    assert (ended["outcome"], ended["cause"]) == ("stopped", "update_stop")
    assert _event_index(journal, "outcome", attempt) > at
    [plan] = [
        b
        for k, b in journal
        if k == "follow_up" and b["event"] == "plan" and b["attempt"] == attempt
    ]
    assert plan["plan"] == "none"
    assert _dispatches(journal, intent) == []  # no rerun of that run, no other launch of `j`


def test_an_earlier_run_still_being_stopped_holds_the_update_and_the_new_run_starts_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-525, DL-426: `j`'s run 1 is being stopped, its wrapper not yet exited, while its row
    has opened run 2, whose start waits for run 1 to settle. An update that changes `j` selects
    run 1's attempt, keeps its first stop cause and waits for its wrapper's end (DL-576). Run
    2's start is launched once, after `config applied`, under revision 2; run 1 gets `none`.
    The test posts the oracle kill to the attempt itself: in the virtual domain the loop waits
    for the wrapper a kill moves to reaping, so no admission can come between the engine's own
    kill and the record."""
    _Procs(monkeypatch)
    downs = _downs(monkeypatch)
    seen: list[object] = []

    async def scenario() -> None:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}))
            await engine.run_until_quiescent(T0)
            attempt, _wrapper = _observed(engine, "j", PGID, wrapper=False)
            for event in NEWER_RUN:
                engine.inject(event)
            await engine.run_until_quiescent(T0)
            engine.attempts.stop(attempt, ORACLE_KILL)
            row = engine.oracle.store.job["j"]
            seen.append((row.run_number, engine.attempts.state(attempt)))
            _estate(tmp_path, _jil({"j": "sleep 31"}))
            answer = await _request(engine, _plan(engine, tmp_path))
            assert isinstance(answer.decision, Admitted)
            seen.append((answer.decision.stop_set, engine.update.stopping, engine.config_rev))
            await engine.run_until_quiescent(T0)
            seen.append((engine.update.stopping, engine.config_rev, list(downs)))
            engine.attempts.status_recorded(attempt, SIGNALED)
            await engine.run_until_quiescent(T0)
            seen.append((engine.update.stopping, engine.config_rev))
            seen.append(attempt)
        finally:
            engine.stops.cancel_all()
            await engine.shutdown()
            _close(engine)

    asyncio.run(scenario())
    attempt = str(seen.pop())
    assert seen == [(2, "STOPPING"), (("j",), True, 1), (True, 1, []), (False, 2)]
    assert downs == ["j"]
    [applied] = _applications(tmp_path)
    assert applied["stopped"] == [["j", "none"]]
    journal = _journal(tmp_path)
    intent, at = _intent_and_applied(journal)
    assert journal[intent][1]["stop"] == [
        {"job": "j", "run_number": 1, "attempt": attempt, "cause": ORACLE_KILL}
    ]
    pending = [b["run_number"] for k, b in journal[:intent] if k == "dispatch_pending"]
    assert pending == [2]
    assert _dispatches(journal, intent) == [(2, 2)]
    assert _dispatches(journal, at) == [(2, 2)]  # after the application only


@pytest.mark.parametrize("row", ["RUNNING", "INACTIVE"])
def test_a_named_job_with_no_process_the_engine_owns_is_down_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """DL-525, DL-432: an operator's status puts changed `j` in a row with no process behind
    it. Live, it is in the stop set and down at once; not live, it is not stopped. Either way
    the update applies in its admission's step, and `j` gets no launch from it."""
    _Procs(monkeypatch)
    seen: list[object] = []

    async def scenario() -> None:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            engine.inject(Event(at=T0, kind="STATUS", payload={"job": "j", "status": row}))
            await engine.run_until_quiescent(T0)
            _estate(tmp_path, _jil({"j": "sleep 31"}))
            answer = await _request(engine, _plan(engine, tmp_path))
            assert isinstance(answer.decision, Admitted)
            seen.append((answer.decision.stop_set, engine.update.stopping, engine.config_rev))
        finally:
            await engine.shutdown()
            _close(engine)

    asyncio.run(scenario())
    stops = ("j",) if row == "RUNNING" else ()
    assert seen == [(stops, False, 2)]
    [applied] = _applications(tmp_path)
    assert applied["stopped"] == [[job, "none"] for job in stops]
    assert _dispatches(_journal(tmp_path), 0) == []


# ---------------------------------------------------------------- a restart while the update waits


def test_a_restart_while_the_update_waits_for_an_owned_process_waits_for_the_same_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-525, DL-433: the engine dies while an update waits for the attempt it selected for
    `j`, run 1 of an INACTIVE row, still stopping with no record. The restart restores the
    update stopping with `j` open and the same attempt, observes that attempt (it ended with
    the engine), and applies once."""
    _Procs(monkeypatch)
    selected: list[str] = []

    async def first() -> None:
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        attempt, _wrapper = _observed(engine, "j", PGID)
        selected.append(attempt)
        engine.inject(Event(at=T0, kind="STATUS", payload=INACTIVE))
        await engine.run_until_quiescent(T0)
        _estate(tmp_path, _jil({"j": "sleep 31"}))
        answer = await _request(engine, _plan(engine, tmp_path))
        assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ("j",)
        assert engine.update.stopping and engine.config_rev == 1
        await _stopping(engine, attempt)
        await _crash(engine)

    asyncio.run(first())
    [attempt] = selected
    seen: list[object] = []

    async def restart() -> None:
        engine = await _resume(tmp_path, T0 + timedelta(minutes=1))
        try:
            tier = engine.update.tier
            assert tier is not None
            seen.append((engine.update.stopping, set(tier.open), dict(engine.update._attempts)))
            await engine.run_until_quiescent(engine.clock.now())
            seen.append((engine.update.stopping, engine.config_rev))
        finally:
            engine.stops.cancel_all()
            await engine.shutdown()
            _close(engine)

    asyncio.run(restart())
    assert seen == [(True, {"j"}, {"j": attempt}), (False, 2)]
    [applied] = _applications(tmp_path)
    assert applied["stopped"] == [["j", "none"]]
    journal = _journal(tmp_path)
    intent, at = _intent_and_applied(journal)
    assert [entry["attempt"] for entry in journal[intent][1]["stop"]] == [attempt]
    assert _event_index(journal, "outcome", attempt) > at  # kept for the application
    assert _dispatches(journal, intent) == []
    assert _dispatches(journal, at) == []
