"""Job-owned ticks through ordinary admission and the engine loop."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleResume, ScheduleTick
from dsl41.job_timer import JobTimer, JobTimerError
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import Attempt, apply_attempt
from dsl41.runner_clock import VirtualClock
from dsl41.runner_journal import Journal, oracle_rows, read_attempts, read_journal, restore_oracle
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_store import MemoryStore
from dsl41.semantics import DEFAULTS

OPEN = datetime(2026, 7, 1, 7, 59)
DUE = datetime(2026, 7, 1, 8)
NEXT = DUE + timedelta(minutes=1)


def estate(*, times: str = "08:00,08:01,08:02", extra: str = "", gated: bool = True) -> str:
    condition = "condition: s(anchor)\n" if gated else ""
    return (
        "insert_job: anchor\njob_type: c\ncommand: true\n\n"
        f"insert_job: a\njob_type: c\ncommand: true\n{condition}"
        f'date_conditions: 1\ndays_of_week: all\nstart_times: "{times}"\n{extra}\n'
    )


def activated(*, opening: datetime = OPEN, **kwargs) -> Oracle:
    oracle = Oracle(lower_source(estate(**kwargs)))
    apply_attempt(
        oracle,
        Attempt(
            at=opening,
            index=1,
            request_id="engine:1",
            fingerprint="resume",
            source="scheduler",
            schedule=ScheduleResume(
                opening=opening, admission_floor=opening, floor=opening, genesis=True
            ),
        ),
    )
    return oracle


def selected(oracle: Oracle) -> ScheduleTick:
    row = oracle.store.job["a"]
    assert row.schedule is not None and row.schedule.pending is not None
    return ScheduleTick(job="a", occurrence=row.schedule.pending, revision=row.state_rev)


def tick_input(tick: ScheduleTick, *, at: datetime | None = None, index: int = 2) -> Attempt:
    return Attempt(
        at=at or tick.occurrence.due,
        index=index,
        request_id=f"engine:{index}",
        fingerprint="tick",
        kind="STARTJOB",
        payload={"job": tick.job},
        source="scheduler",
        schedule=tick,
    )


def test_a_new_occurrence_at_the_same_instant_refuses_the_old_token() -> None:
    oracle = activated()
    old = selected(oracle)
    opts = dict(semantics=DEFAULTS, tz_aliases=None, default_tz=None, schedule_at=OPEN)
    oracle.replace_catalog(lower_source(estate(times="08:00,08:03")), **opts)
    current = selected(oracle)
    assert old.occurrence.due == current.occurrence.due == DUE
    assert old.occurrence.token != current.occurrence.token
    result = apply_attempt(oracle, tick_input(old)).result
    assert result.code == "stale_occurrence"
    assert result.revisions == {} and selected(oracle) == current
    assert apply_attempt(oracle, tick_input(current, index=3)).result.decision == "applied"
    assert oracle.store.job["a"].armed
    assert selected(oracle).occurrence.due == DUE + timedelta(minutes=3)


def test_a_revision_mismatch_leaves_the_current_occurrence_due() -> None:
    oracle = activated()
    old = selected(oracle)
    oracle.feed(Event(at=OPEN, kind="ON_HOLD", payload={"job": "a"}))
    current = selected(oracle)
    assert old.occurrence == current.occurrence and old.revision + 1 == current.revision
    assert apply_attempt(oracle, tick_input(old)).result.code == "precondition_failed"
    assert selected(oracle) == current
    assert apply_attempt(oracle, tick_input(current, index=3)).result.decision == "applied"
    assert oracle.store.job["a"].run_number == 0


def test_armed_hold_moves_only_one_revision_when_the_visible_due_moves() -> None:
    oracle = activated(opening=DUE)
    oracle.feed(Event(at=DUE, kind="ON_HOLD", payload={"job": "a"}))
    at_opening = selected(oracle)
    assert at_opening.occurrence.due == DUE
    apply_attempt(oracle, tick_input(at_opening))
    second = selected(oracle)
    assert oracle.store.job["a"].armed and second.occurrence.due == NEXT
    applied = apply_attempt(oracle, tick_input(second, at=NEXT + timedelta(seconds=15), index=3))
    assert applied.result.revisions == {"job:a": second.revision + 1}
    assert oracle.store.job["a"].armed and oracle.store.job["a"].run_number == 0
    assert selected(oracle).occurrence.due == NEXT + timedelta(minutes=1)


def test_fork_and_restoration_keep_the_pending_identity() -> None:
    from dsl41.oracle_state import CarriedRows

    oracle = activated()
    original = selected(oracle)
    forked = oracle.fork()
    restored = restore_oracle(oracle.catalog, CarriedRows.model_validate(oracle_rows(oracle)))
    assert selected(forked) == selected(restored) == original
    apply_attempt(forked, tick_input(original))
    assert selected(oracle) == selected(restored) == original
    assert selected(forked).occurrence.due == NEXT


def test_a_due_run_window_timer_cancels_the_matching_schedule_tick_before_its_gate() -> None:
    catalog = lower_source(estate(extra='run_window: "08:00-09:00"', gated=False))
    oracle = Oracle(catalog)
    apply_attempt(
        oracle,
        Attempt(
            at=OPEN,
            index=1,
            request_id="engine:1",
            fingerprint="resume",
            source="scheduler",
            schedule=ScheduleResume(opening=OPEN, admission_floor=OPEN, floor=OPEN, genesis=True),
        ),
    )
    oracle.feed(Event(at=OPEN, kind="STARTJOB", payload={"job": "a"}))
    tick = selected(oracle)
    assert oracle.next_timer_due() == tick.occurrence.due == DUE
    result = apply_attempt(oracle, tick_input(tick)).result
    assert result.code == "stale_occurrence"
    assert oracle.store.job["a"].status == "RUNNING"
    assert oracle.store.job["a"].run_number == 1
    assert oracle.store.job["a"].schedule.pending is None


def test_queued_input_wins_the_equal_time_tie() -> None:
    async def run() -> list[Attempt]:
        catalog = lower_source(estate())
        store = MemoryStore()
        engine = Engine(
            catalog,
            clock=VirtualClock(OPEN),
            adapters={"CMD": FakeAdapter()},
            journal=Journal(store),
            scheduler=Scheduler(catalog, start=OPEN),
        )
        try:
            engine.inject(Event(at=DUE, kind="ON_HOLD", payload={"job": "a"}), source="control")
            await engine.run_until_quiescent(DUE)
            return read_attempts(read_journal(store))
        finally:
            await engine.shutdown()

    resume, held, tick = asyncio.run(run())
    assert isinstance(resume.schedule, ScheduleResume)
    assert held.kind == "ON_HOLD" and held.at == DUE
    assert isinstance(tick.schedule, ScheduleTick) and tick.schedule.occurrence.due == DUE
    assert tick.index > held.index


@pytest.mark.parametrize("fault", [JobTimerError("recurrence"), RuntimeError("shared")])
def test_a_tick_fault_stops_selection_without_generic_quarantine(monkeypatch, fault) -> None:
    original = JobTimer.next
    calls = []

    def advance(self, at, *, inclusive=False):
        if at == DUE and not inclusive:
            calls.append(at)
            raise fault
        return original(self, at, inclusive=inclusive)

    monkeypatch.setattr(JobTimer, "next", advance)

    async def run() -> None:
        catalog = lower_source(estate())
        store = MemoryStore()
        engine = Engine(
            catalog,
            clock=VirtualClock(OPEN),
            adapters={"CMD": FakeAdapter()},
            journal=Journal(store),
            scheduler=Scheduler(catalog, start=OPEN),
        )
        try:
            for _ in range(2):
                with pytest.raises(type(fault)) as raised:
                    await engine.run_until_quiescent(DUE)
                assert raised.value is fault
            [resume] = read_attempts(read_journal(store))
            assert isinstance(resume.schedule, ScheduleResume)
            assert engine.quarantined == [] and calls == [DUE]
            assert selected(engine.oracle).occurrence.due == DUE
        finally:
            await engine.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("edge", ["before", "after"])
def test_resume_keeps_the_dispatch_bound_for_a_lost_attempt(tmp_path, monkeypatch, edge) -> None:
    from contextlib import closing

    from test_runner_scheduler import _Wall

    from dsl41.runner_adapters import LocalCommandAdapter
    from dsl41.runner_journal import (
        load_configuration,
        open_reader,
        read_offline,
        read_snapshot,
        replay_inputs,
        replay_store,
    )
    from dsl41.runner_startup import resume_run, start_run

    class Cut(RuntimeError):
        pass

    async def run() -> None:
        catalog = lower_source(estate(times="08:00", gated=False))
        root = tmp_path / "r"
        dispatched = DUE + timedelta(minutes=1)
        restarted = DUE + timedelta(minutes=30)
        adapters = {"CMD": LocalCommandAdapter()}

        async def reopen():
            return await resume_run(
                catalog,
                root,
                clock=_Wall(restarted),
                adapters=adapters,
                scheduler=Scheduler(catalog, start=restarted),
            )

        async def close(engine):
            await engine.shutdown()
            engine.journal.close()

        wall = _Wall(OPEN)
        engine = start_run(
            catalog,
            root,
            clock=wall,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=OPEN),
            non_idempotent={"a": "synthetic interrupted effect"},
        )
        await engine.run_until_quiescent(OPEN)
        anchor = engine.take_snapshot()
        append = Journal.append

        def stop_after_dispatch(self, *records, **kwargs):
            seq = append(self, *records, **kwargs)
            if any(record.kind == "dispatch" for record in records):
                raise Cut("between durable dispatch and wrapper launch")
            return seq

        try:
            wall.at = dispatched
            with monkeypatch.context() as scoped:
                scoped.setattr(Journal, "append", stop_after_dispatch)
                with pytest.raises(Cut, match="durable dispatch"):
                    await engine.run_until_quiescent(dispatched)
        finally:
            await close(engine)
        assert not list((root / "runs").rglob("status.json"))

        engine = await reopen()
        admit = Journal.admission

        def stop_at_resume(self, attempt, result, *also, **kwargs):
            assert isinstance(attempt.schedule, ScheduleResume)
            assert attempt.at == DUE
            assert attempt.schedule.admission_floor == dispatched
            assert attempt.schedule.floor == restarted
            if edge == "after":
                admit(self, attempt, result, *also, **kwargs)
            raise Cut("at RESUME commit")

        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(Journal, "admission", stop_at_resume)
                with pytest.raises(Cut, match="at RESUME commit"):
                    await engine.run_until_quiescent(restarted)
        finally:
            await close(engine)

        engine = await reopen()
        try:
            assert engine.oracle._now == DUE
            assert engine.frontiers.at == (dispatched if edge == "after" else DUE)
            await engine.run_until_quiescent(restarted)
            row = engine.oracle.store.job["a"]
            assert (row.status, row.on_hold, row.status_at) == ("FAILURE", True, dispatched)
            wires = read_journal(root)
            [opened] = [row for row in wires if row["rec"] == "dispatch"]
            [held] = [row for row in wires if row.get("source") == "reconcile"]
            resumes = [row for row in wires if row.get("schedule", {}).get("action") == "resume"]
            assert opened["started_at"] == held["at"] == dispatched.isoformat()
            assert "ended_at" not in held["payload"]
            assert len(resumes) == (3 if edge == "after" else 2)
            assert all(row["at"] == DUE.isoformat() for row in resumes[1:])
            with closing(open_reader(root)) as store:
                from_genesis = replay_store(store, where="native recovery")
                saved = read_snapshot(store, where="native recovery")
                assert saved is not None and saved.seq == anchor
                anchored = restore_oracle(catalog, saved.rows)
                tail = read_offline(
                    store,
                    anchor,
                    where="anchored recovery",
                    configs=lambda rev: load_configuration(store, rev, where="anchored recovery"),
                    open_table=saved.open,
                )
                replay = replay_inputs(anchored, tail.wires, frontiers=saved.frontiers)
                assert engine.frontiers == from_genesis.replay.frontiers == replay.frontiers
                assert oracle_rows(engine.oracle) == oracle_rows(from_genesis.oracle)
                assert oracle_rows(engine.oracle) == oracle_rows(anchored)
        finally:
            await close(engine)

    asyncio.run(run())
