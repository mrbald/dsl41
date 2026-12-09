"""Definition swaps invalidate a job's obsolete start work inside ordinary admission."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from reload_fixtures import prepare_estate
from test_update_wiring import Estate, _plan, _request

from dsl41 import main_config
from dsl41.oracle_state import Event
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import VirtualClock
from dsl41.runner_journal import open_reader, oracle_rows, replay_store
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_startup import start_run

OPEN = datetime(2026, 7, 1, 8, 59)
DUE = OPEN + timedelta(minutes=1)
EDIT = DUE + timedelta(minutes=2)
EDGE = DUE + timedelta(minutes=5)
Y = "insert_job: y\njob_type: c\ncommand: true\n\n"
P = "insert_job: p\njob_type: b\n\n"


def definition(*, member=False, when="09:00", command="true", extra="", condition="s(y)"):
    box = "box_name: p\n" if member else ""
    dates = (
        "" if when is None else f'date_conditions: 1\ndays_of_week: all\nstart_times: "{when}"\n'
    )
    return (
        Y
        + (P if member else "")
        + f"insert_job: x\njob_type: c\ncommand: {command}\n{box}condition: {condition}\n{dates}{extra}\n"
    )


def start(home, estate, at=OPEN):
    prepared = prepare_estate(estate.dir)
    catalog = prepared.catalog
    engine = start_run(
        catalog,
        home / "run",
        clock=VirtualClock(at),
        adapters={"CMD": FakeAdapter()},
        scheduler=Scheduler(catalog, start=at, default_tz="UTC"),
        launched=main_config.profile_of(prepared),
        source_capture=main_config.encoded_parts(prepared),
    )
    return engine


async def update(engine, estate, text, *, at=EDIT):
    await engine.clock.wait_until(at)
    estate.write(text)
    answer = engine.request_update(
        _request(engine, _plan(engine, estate), rid=f"edit-{engine.config_rev}")
    )
    await engine.run_until_quiescent(at)
    assert answer.result().applied.result()["rev"] == engine.config_rev


def event(engine, kind, at, **payload):
    engine.inject(Event(at=at, kind=kind, payload=payload), source="control")


def replay(engine):
    with closing(open_reader(engine.run_root)) as store:
        result = replay_store(store, where="job edit regression")
        assert result.replay.frontiers == engine.frontiers
        assert oracle_rows(result.oracle) == oracle_rows(engine.oracle)


async def close(engine):
    await engine.shutdown()
    engine.journal.close()


@pytest.mark.parametrize("member", [False, True])
def test_bug120_update_retires_the_old_arm(tmp_path, member):
    async def run():
        estate = Estate(tmp_path, definition(member=member))
        engine = start(tmp_path, estate)
        try:
            if member:
                event(engine, "STARTJOB", OPEN, job="p")
            await engine.run_until_quiescent(DUE)
            assert engine.oracle.store.job["x"].armed
            await update(engine, estate, definition(member=member, when="18:00"))
            event(engine, "STATUS", EDGE, job="y", status="SUCCESS")
            await engine.run_until_quiescent(EDGE)
            row = engine.oracle.store.job["x"]
            assert (row.armed, row.run_number) == (False, 0)
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


def test_bug121_removing_dates_wakes_the_waiting_member_once(tmp_path):
    async def run():
        estate = Estate(tmp_path, definition(member=True, when="18:00"))
        engine = start(tmp_path, estate)
        try:
            event(engine, "STARTJOB", OPEN, job="p")
            event(engine, "STATUS", OPEN, job="y", status="SUCCESS")
            await engine.run_until_quiescent(DUE)
            assert engine.oracle.store.job["p"].status == "RUNNING"
            assert engine.oracle.store.job["x"].run_number == 0
            await update(engine, estate, definition(member=True, when=None))
            await engine.run_until_quiescent(EDGE)
            assert engine.oracle.store.job["x"].run_number == 1
            assert engine.oracle.store.job["x"].status == "SUCCESS"
            assert engine.oracle.store.job["p"].status == "SUCCESS"
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


@pytest.mark.parametrize("masked", [False, True])
def test_calendar_row_edit_leaves_the_adjudicated_arm(tmp_path, masked):
    def text(hour):
        times = 'start_times: "09:00,18:00"\n' if masked else ""
        return (
            definition(when=None, extra=f"date_conditions: 1\nrun_calendar: dates\n{times}")
            + f"calendar: dates\n07/01/2026 09:00\n07/01/2026 {hour}:00\n\n"
        )

    async def run():
        estate = Estate(tmp_path, text(18))
        engine = start(tmp_path, estate)
        try:
            await engine.run_until_quiescent(DUE)
            prior = engine.oracle.store.job["x"]
            assert prior.armed and prior.schedule.pending.due.hour == 18
            await update(engine, estate, text(19))
            row = engine.oracle.store.job["x"]
            assert row.armed
            if masked:
                assert row.schedule.pending == prior.schedule.pending
            else:
                assert row.schedule.pending.due.hour == 19
                assert row.schedule.pending.token != prior.schedule.pending.token
            event(engine, "STATUS", EDGE, job="y", status="SUCCESS")
            await engine.run_until_quiescent(EDGE)
            assert engine.oracle.store.job["x"].run_number == 1
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["related_job", "seed", "command", "alarm"])
def test_own_definition_comparison_retains_equal_spec_occurrence(tmp_path, kind):
    async def run():
        before = definition(when="09:00,18:00")
        estate = Estate(tmp_path, before)
        engine = start(tmp_path, estate)
        try:
            await engine.run_until_quiescent(DUE)
            prior = engine.oracle.store.job["x"]
            assert prior.armed
            if kind == "related_job":
                edited = before.replace(Y, Y.replace("true", "false"))
            elif kind == "seed":
                edited = before + "status: ON_HOLD\n"
            else:
                edited = (
                    before.replace("command: true\ncondition", "command: false\ncondition")
                    if kind == "command"
                    else before + "alarm_if_fail: 1\n"
                )
            await update(engine, estate, edited)
            row = engine.oracle.store.job["x"]
            assert row.armed == (kind in ("related_job", "seed"))
            assert row.schedule.pending == prior.schedule.pending
            assert row.run_number == 0 and not row.on_hold
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


@pytest.mark.parametrize("edge", ["inside", "defer", "skip"])
def test_a_window_edit_revisits_only_its_waiting_member(edge):
    from dsl41.ir import lower_source
    from dsl41.oracle import Oracle
    from test_update_wiring import _swap

    def windows(window):
        return definition(
            member=True, when=None, extra=f'date_conditions: 1\nrun_window: "{window}"'
        )

    now = DUE
    oracle = Oracle(lower_source(windows("10:00-11:00")))
    oracle.feed(Event(at=now, kind="STATUS", payload={"job": "y", "status": "SUCCESS"}))
    oracle.feed(Event(at=now, kind="STARTJOB", payload={"job": "p"}))
    assert any(at.hour == 10 and name == "x" for at, name, _ in oracle.pending_timers())
    moved = {"inside": "08:59-10:00", "defer": "11:00-12:00", "skip": "07:00-08:59"}[edge]
    _swap(oracle, lower_source(windows(moved)))
    oracle.advance(EDIT)
    assert not oracle.store.job["p"].window_skipped_members
    assert oracle.store.job["p"].status == "RUNNING"
    assert oracle.store.job["x"].run_number == (1 if edge == "inside" else 0)
    starts = [(at.hour, name) for at, name, kind in oracle.pending_timers() if kind == "run_window"]
    assert starts == ([(11, "x")] if edge == "defer" else [])
    assert any(t.transition == "SCHED_NO_START" for t in oracle.trace()) == (edge == "skip")


def test_populated_edit_carry_survives_second_swap_fork_and_bare_snapshot():
    from dsl41.ir import lower_source
    from dsl41.oracle import Oracle
    from test_update_wiring import _round_trip, _swap

    first = definition(member=True)
    second = definition(member=True, when=None)
    last = second.replace(Y, Y.replace("true", "false"))
    oracle = Oracle(lower_source(first))
    assert "edited_jobs" not in oracle_rows(oracle)
    assert "edited_jobs" not in oracle_rows(_round_trip(oracle, oracle.catalog))
    oracle.feed(Event(at=OPEN, kind="STARTJOB", payload={"job": "p"}))
    oracle.feed(Event(at=DUE, kind="STARTJOB", payload={"job": "x"}))
    assert oracle.store.job["x"].armed
    _swap(oracle, lower_source(second))
    _swap(oracle, lower_source(last))
    assert oracle_rows(oracle)["edited_jobs"] == {"x": True, "y": False}
    twin = oracle.fork()
    saved = _round_trip(oracle, oracle.catalog)
    for view in (oracle, twin, saved):
        assert view.store.job["x"].armed
        view.feed(Event(at=EDIT, kind="STATUS", payload={"job": "y", "status": "SUCCESS"}))
        assert not view.store.job["x"].armed and view.store.job["x"].run_number == 1
        assert "edited_jobs" not in oracle_rows(view)
    assert oracle_rows(oracle) == oracle_rows(saved) == oracle_rows(twin)


@pytest.mark.parametrize("repair", ["same_condition", "woken", "seed", "window"])
def test_natural_fault_denies_edit_wakes_and_arm_replacement(tmp_path, repair):
    from dsl41.oracle_state import CarriedRows
    from dsl41.runner_journal import restore_oracle
    from test_job_schedule_faults import DUE as fault_at, OPEN as opens, _source
    from test_update_wiring import _swap

    dates = 'date_conditions: 1\nrun_calendar: daily\nstart_times: "08:00"\n'
    healthy_dates = 'date_conditions: 1\ndays_of_week: all\nstart_times: "18:00"\n'
    gated = 'condition: v(permit) = "yes"\n'

    async def run():
        original = P + _source(tmp_path).replace(gated, "box_name: p\n" + gated)
        estate = Estate(tmp_path, original)
        engine = start(tmp_path, estate, at=opens)
        try:
            event(engine, "STARTJOB", opens, job="p")
            await engine.run_until_quiescent(fault_at)
            row = engine.oracle.store.job["A"]
            fault = row.schedule_halt
            assert fault is not None and row.armed
            at = fault_at + timedelta(minutes=2)
            if repair == "window":
                repaired = original.replace(
                    dates, 'date_conditions: 1\nrun_window: "09:00-10:00"\n'
                )
            else:
                repaired = original.replace(dates, healthy_dates)
            await update(engine, estate, repaired, at=at)
            row = engine.oracle.store.job["A"]
            assert row.schedule_halt == fault and not row.armed and row.schedule.pending is None
            assert not any(
                job == "A" and kind == "run_window"
                for _, job, kind in engine.oracle.pending_timers()
            )
            if repair != "window":
                event(engine, "SET_GLOBAL", at, name="permit", value="yes")
                await engine.run_until_quiescent(at)
                undated = repaired.replace(healthy_dates, "")
                if repair == "woken":
                    undated = undated.replace(gated, "condition: s(B)\n")
                elif repair == "seed":
                    undated = undated.replace(gated, 'condition: v(fresh) = "yes"\n')
                    undated += "\ninsert_global: fresh\nvalue: yes\n"
                # The same owed wake, restored as a bare directly fed oracle.
                bare = restore_oracle(
                    engine.oracle.catalog, CarriedRows.model_validate(oracle_rows(engine.oracle))
                )
                await update(engine, estate, undated, at=at + timedelta(minutes=1))
                if repair == "seed":
                    assert engine.oracle.store.globals_["fresh"].value == "yes"
                _swap(bare, engine.oracle.catalog)
                bare.advance(at + timedelta(minutes=1))
                bare.feed(
                    Event(at=at + timedelta(minutes=1), kind="FORCE_STARTJOB", payload={"job": "A"})
                )
                assert bare.store.job["A"].schedule_halt == fault
                assert bare.store.job["A"].run_number == 0
            assert engine.oracle.store.job["A"].schedule_halt == fault
            assert engine.oracle.store.job["A"].run_number == 0
            assert engine.oracle.store.job["p"].status == "RUNNING"
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


@pytest.mark.parametrize("blocked", ["ON_HOLD", "ON_ICE", "INACTIVE", "SUCCESS"])
def test_date_removal_preserves_member_flags_and_existing_verdicts(tmp_path, blocked):
    sibling = (
        "\ninsert_job: z\njob_type: c\nbox_name: p\ncommand: true\ncondition: v(permit) = yes\n"
    )

    async def run():
        estate = Estate(tmp_path, definition(member=True, when="18:00") + sibling)
        engine = start(tmp_path, estate)
        try:
            event(engine, "STARTJOB", OPEN, job="p")
            event(engine, "STATUS", OPEN, job="y", status="SUCCESS")
            if blocked.startswith("ON_"):
                event(engine, blocked, OPEN, job="x")
            else:
                event(engine, "STATUS", OPEN, job="x", status=blocked)
            await engine.run_until_quiescent(DUE)
            await update(engine, estate, definition(member=True, when=None) + sibling)
            row = engine.oracle.store.job["x"]
            box = engine.oracle.store.job["p"]
            assert row.run_number == 0 and box.status == "RUNNING"
            assert row.on_hold == (blocked == "ON_HOLD")
            assert row.on_ice == (blocked == "ON_ICE")
            assert row.status == ("SUCCESS" if blocked == "SUCCESS" else "INACTIVE")
            assert ("x" in box.window_skipped_members) == (blocked == "INACTIVE")
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


def test_restart_runs_a_durable_edits_owed_reset_through_resume(tmp_path, monkeypatch):
    from dsl41.runner import Engine
    from dsl41.runner_journal import read_journal
    from dsl41.runner_startup import resume_run

    class Cut(RuntimeError):
        pass

    async def run():
        estate = Estate(tmp_path, definition(member=True, when="18:00"))
        engine = start(tmp_path, estate)
        admit = Engine._admit_and_apply

        async def cut(self, pending):
            if self is engine and self.config_rev == 2 and pending.ev is None:
                raise Cut("config applied before its time input")
            return await admit(self, pending)

        try:
            event(engine, "STARTJOB", OPEN, job="p")
            event(engine, "STATUS", OPEN, job="y", status="SUCCESS")
            await engine.run_until_quiescent(DUE)
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "_admit_and_apply", cut)
                with pytest.raises(Cut, match="config applied"):
                    await update(engine, estate, definition(member=True, when=None))
            assert engine.oracle.store.job["x"].run_number == 0
            assert oracle_rows(engine.oracle)["edited_jobs"] == {"x": True}
        finally:
            await close(engine)
        catalog = estate.catalog
        root = tmp_path / "run"
        resumed = await resume_run(
            catalog,
            root,
            clock=VirtualClock(EDGE),
            adapters={"CMD": FakeAdapter()},
            scheduler=Scheduler(catalog, start=EDGE, default_tz="UTC"),
        )
        try:
            assert oracle_rows(resumed.oracle)["edited_jobs"] == {"x": True}
            await resumed.run_until_quiescent(EDGE)
            assert resumed.oracle.store.job["x"].run_number == 1
            assert resumed.oracle.store.job["x"].status == "SUCCESS"
            assert "edited_jobs" not in oracle_rows(resumed.oracle)
            rows = read_journal(root)
            assert sum(r["rec"] == "dispatch" and r["job"] == "x" for r in rows) == 1
            replay(resumed)
        finally:
            await close(resumed)

    asyncio.run(run())


def test_exhausted_edited_member_warns_without_resolving_the_box(tmp_path):
    text = (
        definition(member=True, when=None, extra="date_conditions: 1\nrun_calendar: dates\n")
        + "\ncalendar: dates\n07/01/2026 09:00\n"
    )

    async def run():
        estate = Estate(tmp_path, text)
        engine = start(tmp_path, estate)
        try:
            event(engine, "STARTJOB", OPEN, job="p")
            await engine.run_until_quiescent(DUE)
            row = engine.oracle.store.job["x"]
            assert row.armed and row.schedule.pending is None
            await update(
                engine, estate, text.replace("condition: s(y)", "alarm_if_fail: 1\ncondition: s(y)")
            )
            row = engine.oracle.store.job["x"]
            assert not row.armed and row.schedule.pending is None and row.run_number == 0
            assert engine.oracle.store.job["p"].status == "RUNNING"
            [warning] = [t for t in engine.oracle.trace() if t.transition == "SCHED_NO_START"]
            assert warning.job == "x" and "'p'" in warning.cause
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


def test_held_window_member_keeps_its_way_to_start_after_edit(tmp_path):
    def window(command):
        return definition(
            member=True,
            when=None,
            command=command,
            extra='date_conditions: 1\nrun_window: "10:00-11:00"',
        )

    async def run():
        opens = DUE.replace(hour=10)
        estate = Estate(tmp_path, window("true"))
        engine = start(tmp_path, estate)
        try:
            event(engine, "STARTJOB", OPEN, job="p")
            event(engine, "STATUS", OPEN, job="y", status="SUCCESS")
            event(engine, "ON_HOLD", EDIT, job="x")
            await engine.run_until_quiescent(opens)
            assert engine.oracle.store.job["x"].armed and engine.oracle.store.job["x"].on_hold
            await update(engine, estate, window("false"), at=opens + timedelta(minutes=1))
            assert (
                engine.oracle.store.job["x"].on_hold
                and engine.oracle.store.job["x"].run_number == 0
            )
            event(engine, "OFF_HOLD", opens + timedelta(minutes=5), job="x")
            await engine.run_until_quiescent(opens + timedelta(minutes=5))
            assert engine.oracle.store.job["x"].run_number == 1
            assert engine.oracle.store.job["p"].status == "SUCCESS"
            replay(engine)
        finally:
            await close(engine)

    asyncio.run(run())


def test_restoring_the_bare_oracle_drops_owed_edits_for_absent_jobs():
    from dsl41.ir import lower_source
    from dsl41.oracle import Oracle
    from dsl41.oracle_state import CarriedRows
    from dsl41.runner_journal import restore_oracle
    from test_update_wiring import _swap

    oracle = Oracle(lower_source(definition()))
    oracle.feed(Event(at=DUE, kind="STARTJOB", payload={"job": "x"}))
    _swap(oracle, lower_source(definition(command="false")))
    rows = CarriedRows.model_validate(oracle_rows(oracle))
    assert rows.edited_jobs == {"x": False}
    restored = restore_oracle(lower_source(Y), rows)
    assert "edited_jobs" not in oracle_rows(restored)
    restored.advance(EDIT)
