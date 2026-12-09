"""Schedule accounting, trusted receipts and operator readers at their public seams."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

import pytest

from dsl41.autocal import compile_calendar
from dsl41.canon import canonical_bytes, decode
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleProbeRefusal, ScheduleResume
from dsl41.job_timer import JobTimer, TimerSpec, next_eligible_day, read_day_source
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event, OracleError
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import ApplyResult, Attempt, apply_attempt, trial_apply
from dsl41.runner_clock import VirtualClock
from dsl41.runner_control import ControlServer
from dsl41.runner_journal import (
    OpenTable,
    Position,
    StoredStateRefused,
    decode_snapshot,
    encode_snapshot,
)
from dsl41.runner_admission import Frontiers
from dsl41.state_machine import StatechartError
from test_job_schedule_edits import DUE, EDIT, OPEN, definition
from test_reload_update import active_schedule, consume_owned_tick, owned_tick, swap_schedule

START_DAY = date(2026, 1, 1)


def test_next_day_accepts_a_standard_run_date_after_an_extended_exclusion():
    catalog = lower_source(
        "calendar: run_dates\n01/01/2026\n01/02/2026\n\n"
        "extended_calendar: january_first\nworkday: all\ncondition: JAN#01\n"
    )
    run_rows = read_day_source(catalog.calendars["run_dates"], catalog, None)
    exclude = compile_calendar(catalog.calendars["january_first"], catalog)
    assert next_eligible_day(frozenset(run_rows), exclude, START_DAY) == date(2026, 1, 2)


def test_daily_calendar_without_a_day_in_the_bounded_exclusion_probe():
    catalog = lower_source("extended_calendar: every_day\nworkday: all\ncondition: DAILY\n")
    run = compile_calendar(catalog.calendars["every_day"], catalog)
    exclusions = frozenset(START_DAY + timedelta(days=offset) for offset in range(732))
    assert next_eligible_day(run, frozenset({START_DAY}), START_DAY) == date(2026, 1, 2)
    assert next_eligible_day(run, exclusions, START_DAY) is None


def test_exclude_only_probe_keeps_weekdays_that_survive_an_extended_exclusion():
    catalog = lower_source(
        "extended_calendar: january_first\nworkday: all\ncondition: JAN#01\n\n"
        "insert_job: j\njob_type: c\ncommand: true\ndate_conditions: 1\n"
        'start_times: "08:00"\nexclude_calendar: january_first\n'
    )
    spec = TimerSpec.capture(catalog, "j")
    assert spec is not None
    timer = JobTimer(spec)
    anchor = datetime(2026, 1, 1)
    timer.probe_calendar(anchor)
    assert timer.next(anchor) == datetime(2026, 1, 2, 8)


def test_replayed_probe_for_a_different_catalog_aborts_before_schedule_delivery():
    oracle = Oracle(lower_source(definition()))
    resume = ScheduleResume(
        opening=OPEN,
        admission_floor=OPEN,
        floor=DUE,
        configuration=1,
        probes=(ScheduleProbeRefusal(job="missing", at=DUE, cause="wrong catalog"),),
    )
    with pytest.raises(StatechartError, match="schedule probes name unknown schedules"):
        trial_apply(
            oracle,
            Attempt(
                at=OPEN,
                index=1,
                request_id="engine:1",
                fingerprint="resume",
                source="scheduler",
                schedule=resume,
            ),
        )
    assert oracle.store.schedule_floor is None and not oracle.trace()


@pytest.mark.parametrize("replacement", ["18:00", None])
def test_corrupt_applied_decision_cannot_consume_a_superseded_occurrence(replacement):
    oracle = active_schedule(lower_source(definition()), OPEN)
    stale = owned_tick(oracle, "x")
    swap_schedule(oracle, lower_source(definition(when=replacement)), OPEN)
    with pytest.raises(OracleError, match="applied tick does not name the pending occurrence"):
        apply_attempt(
            oracle,
            stale,
            decided=ApplyResult(index=stale.index, request_id=stale.request_id, decision="applied"),
        )
    assert oracle.store.job["x"].run_number == 0


def test_unchanged_schedule_projection_does_not_advance_job_revision():
    catalog = lower_source(definition())
    oracle = active_schedule(catalog, OPEN)
    original = oracle.store.job["x"]
    previous = {"x": oracle.store.schedule_projection("x")}
    swap_schedule(oracle, catalog, EDIT)
    assert oracle.store.revise_schedule_swap(previous) == {}
    assert oracle.store.job["x"] == original


@pytest.mark.parametrize("edited, wake", [("ghost", True), ("x", False), ("x", True)])
def test_snapshot_rejects_an_invalid_owed_edit(edited, wake):
    oracle = active_schedule(lower_source(definition()), OPEN)
    swap_schedule(oracle, lower_source(definition(command="false")), EDIT)
    payload = decode(
        encode_snapshot(
            oracle, frontiers=Frontiers(), position=Position(), config_rev=2, open_table=OpenTable()
        )
    )
    payload["oracle"]["edited_jobs"] = {edited: True if edited == "ghost" or not wake else "true"}
    payload["oracle"]["wake_owed"] = wake
    with pytest.raises(StoredStateRefused, match="does not identify an owed job edit"):
        decode_snapshot(1, canonical_bytes(payload), where="invalid carried edit")


def test_busy_schedule_swap_probes_the_replacement_and_keeps_the_queue_rank():
    text = (
        "insert_resource: slot\nres_type: R\namount: 1\n\n"
        "insert_job: holder\njob_type: c\ncommand: true\nresources: (slot,QUANTITY=1)\n\n"
        + definition(extra="resources: (slot,QUANTITY=1)\n")
    )
    oracle = active_schedule(lower_source(text), OPEN)
    oracle.feed(Event(at=OPEN, kind="STARTJOB", payload={"job": "holder"}))
    oracle.feed(Event(at=OPEN, kind="STATUS", payload={"job": "y", "status": "SUCCESS"}))
    tick = owned_tick(oracle, "x")
    assert apply_attempt(oracle, tick).result.decision == "applied"
    queued = oracle.store.job["x"]
    assert queued.status == "QUE_WAIT" and queued.waiter_seq is not None
    swap_schedule(oracle, lower_source(text.replace('"09:00"', '"18:00"')), EDIT)
    updated = oracle.store.job["x"]
    assert updated.status == "QUE_WAIT" and updated.waiter_seq == queued.waiter_seq
    assert updated.schedule.boundary == EDIT and updated.schedule.pending is None
    assert oracle.store.schedule_specs["x"].times == ((18, 0),)


@pytest.mark.parametrize("iced", [False, True])
def test_editor_withdraws_a_member_arm_when_its_window_cannot_supply_a_start(iced):
    sibling = (
        "\ninsert_job: z\njob_type: c\nbox_name: p\ncommand: true\ncondition: v(permit) = yes\n"
    )
    oracle = active_schedule(lower_source(definition(member=True) + sibling), OPEN)
    oracle.feed(Event(at=OPEN, kind="STARTJOB", payload={"job": "p"}))
    assert consume_owned_tick(oracle, "x") == DUE
    assert oracle.store.job["x"].armed
    if iced:
        oracle.feed(Event(at=DUE, kind="ON_ICE", payload={"job": "x"}))
    edit = 'date_conditions: 1\nrun_window: "10:00-11:00"' if iced else "date_conditions: 1"
    swap_schedule(
        oracle, lower_source(definition(member=True, when=None, extra=edit) + sibling), EDIT
    )
    oracle.advance(EDIT)
    row = oracle.store.job["x"]
    assert (row.armed, row.on_ice, row.run_number) == (False, iced, 0)
    assert not [timer for timer in oracle.pending_timers() if timer[1] == "x"]
    assert oracle.store.job["p"].status == "RUNNING"


def test_explain_reads_an_armed_job_inside_its_window_after_a_zone_only_swap(tmp_path):
    text = definition(when="09:00", condition="s(y)", extra='run_window: "11:00-12:00"')
    catalog = lower_source(text)

    async def scenario():
        clock = VirtualClock(OPEN)
        engine = Engine(catalog, clock=clock, adapters={"CMD": FakeAdapter()})
        try:
            engine.inject(Event(at=DUE, kind="STARTJOB", payload={"job": "x"}))
            await engine.run_until_quiescent(DUE)
            engine.inject(Event(at=EDIT, kind="STATUS", payload={"job": "y", "status": "SUCCESS"}))
            await engine.run_until_quiescent(EDIT)
            assert engine.oracle.store.job["x"].armed
            assert engine.oracle.pending_timers()[0][0] == DUE.replace(hour=11)
            swap_schedule(engine.oracle, catalog, EDIT, zone="Europe/Zurich")
            server = ControlServer(engine, tmp_path / "unused.sock")
            before = engine.oracle.store.job["x"]
            answer = server._explain({"job": "x"})
            assert answer["disposition"] == "admit"
            assert any(row["text"] == "inside run_window" for row in answer["gates"])
            assert engine.oracle.store.job["x"] == before and before.armed
        finally:
            await engine.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [False, True])
def test_operator_reads_open_busy_count_without_advancing_job_state(tmp_path, enabled):
    catalog = lower_source(
        "insert_job: j\njob_type: c\ncommand: true\ndate_conditions: 1\n"
        'days_of_week: all\nstart_times: "09:00,09:01,09:02"\n'
    )

    async def scenario():
        clock = VirtualClock(OPEN)
        engine = Engine(
            catalog,
            clock=clock,
            adapters={"CMD": FakeAdapter(default=None)},
            enable_schedules=enabled,
        )
        try:
            if not enabled:
                engine.inject(Event(at=DUE, kind="STARTJOB", payload={"job": "j"}))
            await engine.run_until_quiescent(DUE)
            before = engine.oracle.store.job["j"]
            assert before.status == "RUNNING" and before.run_number == 1
            await clock.wait_until(EDIT)
            reader = ControlServer(engine, tmp_path / "unused.sock")
            output = reader._status({"job": "j", "schedule_accounting": True})
            assert output["jobs"]["j"]["schedule_accounting"] == {
                "retained": [],
                "open_busy": 2 if enabled else 0,
            }
            assert engine.oracle.store.job["j"] == before
        finally:
            await engine.shutdown()

    asyncio.run(scenario())


def test_busy_schedule_read_keeps_a_real_calendar_refusal_read_only_then_resume_records_it(
    tmp_path,
    monkeypatch,
):
    from dsl41.job_timer import CalendarEvaluationRefused
    from dsl41.runner_startup import resume_run, start_run
    from test_job_schedule_faults import DUE as open_slot, NEXT as restart_at, Wall, _source

    catalog = lower_source(_source(tmp_path, flow="outcome"))
    root = tmp_path / "run"

    async def scenario():
        wall = Wall()
        adapters = {"CMD": FakeAdapter(default=None)}

        def status(engine):
            return ControlServer(engine, root / "unused.sock")._status(
                {"job": "A", "schedule_accounting": True}
            )["jobs"]["A"]

        engine = start_run(catalog, root, clock=wall, adapters=adapters, enable_schedules=True)
        try:
            wall.at = open_slot
            await engine.run_until_quiescent(open_slot)
            before = engine.oracle.store.job["A"]
            assert before.status == "RUNNING" and before.schedule_halt is None
            spec = engine.oracle.store.schedule_specs["A"]
            with pytest.raises(CalendarEvaluationRefused):
                JobTimer(spec).count(before.schedule.boundary, restart_at)
            wall.at = restart_at
            assert status(engine)["schedule_accounting"]["open_busy"] is None
            assert engine.oracle.store.job["A"] == before
        finally:
            await engine.shutdown()
            engine.journal.close()
        resumed = await resume_run(
            catalog, root, clock=wall, adapters=adapters, enable_schedules=True
        )
        reached = asyncio.Event()
        resume_catchup = asyncio.Event()
        control = Engine._control

        async def pause_before_catchup(self, pending):
            if self is resumed and pending.control == "catch_up" and not reached.is_set():
                reached.set()
                await resume_catchup.wait()
            await control(self, pending)

        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "_control", pause_before_catchup)
                loop = asyncio.create_task(resumed.run_until_quiescent(restart_at))
                try:
                    await asyncio.wait_for(reached.wait(), 5)
                    stopped = resumed.oracle.store.job["A"]
                    assert stopped.status == "RUNNING" and stopped.schedule_halt is not None
                    reported = status(resumed)
                    assert reported["schedule_halt"]["site"]["operation"] == "probe"
                    assert reported["schedule_accounting"]["open_busy"] is None
                    assert resumed.oracle.store.job["A"] == stopped
                finally:
                    resume_catchup.set()
                    await asyncio.wait_for(loop, 5)
            assert resumed.oracle.store.job["A"].schedule_halt == stopped.schedule_halt
        finally:
            await resumed.shutdown()
            resumed.journal.close()

    asyncio.run(scenario())
