"""Fault ownership on a production scheduled STARTJOB."""

from __future__ import annotations

import asyncio
import shlex
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from test_job_schedule_faults import DUE, NEXT, OPEN, Wall, _close, _kick, _wait

from dsl41 import job_chart
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleAbort, ScheduleFault, ScheduleTick
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event, RuntimeState
from dsl41.runner_adapters import FakeAdapter, LocalCommandAdapter
from dsl41.runner_control import ControlClient, ControlServer, command
from dsl41.runner_journal import open_reader, oracle_rows, read_journal, replay_inputs, replay_store
from dsl41.runner_startup import resume_run, start_run
from dsl41.state_machine import StatechartError

LATER_SLOT = NEXT + timedelta(days=1)
FAULT = "injected start calculation failure"


def _catalog(root):
    a = shlex.quote(str(root / "A.effect"))
    b = shlex.quote(str(root / "B.effect"))
    return lower_source(
        "insert_resource: R\nres_type: R\namount: 1\n\n"
        f"insert_job: A\njob_type: c\ncommand: echo A >> {a}\nmachine: localhost\n"
        'condition: v(permit) = "yes"\ndate_conditions: 1\ndays_of_week: all\n'
        'start_times: "08:00"\nmust_start_times: +5\nmust_complete_times: +10\n'
        "term_run_time: 1\nresources: (R, QUANTITY=1, FREE=Y)\n\n"
        f"insert_job: B\njob_type: c\ncommand: echo B >> {b}\nmachine: localhost\n"
        f"date_conditions: 1\nrun_calendar: once\n\ncalendar: once\n{DUE:%m/%d/%Y %H:%M}\n"
    )


def _permit(engine):
    engine.inject(Event(at=OPEN, kind="SET_GLOBAL", payload={"name": "permit", "value": "yes"}))


def _assert_never_started(engine, root, first):
    row = engine.oracle.store.job["A"]
    assert row.model_dump(exclude={"schedule", "state_rev", "on_hold"}) == first.model_dump(
        exclude={"schedule", "state_rev", "on_hold"}
    )
    assert not [ev for _, _, ev in engine.oracle.store.timers() if ev.job() == "A"]
    assert not any(entry.job == "A" and entry.run_number for entry in engine.oracle.trace())
    assert not (root / "A.effect").exists()


@pytest.mark.parametrize(
    "calculation", ["condition", "window", "verdict", "admission", "relay", "write", "deadline"]
)
def test_owned_tick_fault_is_replayed_and_clear_checks_its_calculation(
    short_root, monkeypatch, capsys, calculation
):
    catalog = _catalog(short_root)
    root = short_root / "run"
    clock = Wall()
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
    mode = "broken"
    evaluated = []
    window = Oracle._window_side
    condition = Oracle._cond_true
    verdict = job_chart.start_verdict

    def check(at):
        evaluated.append(at)
        if mode == "broken":
            raise KeyError(FAULT)
        if mode == "replay" or (mode == "replay final" and at != LATER_SLOT):
            pytest.fail("replay ran A's failed start calculation")

    def checked_condition(self, cond, evaluator):
        if evaluator == "A":
            check(self._now)
        return condition(self, cond, evaluator)

    def checked_window(self, job_ir):
        if job_ir.name == "A":
            check(self._now)
        return window(self, job_ir)

    def checked_verdict(ctx):
        if ctx.key == "job:A" and ctx.event.payload.scheduled:
            check(ctx.event.payload._oracle._now)
        return verdict(ctx)

    async def run():
        nonlocal mode
        engine = start_run(
            catalog, root, clock=clock, adapters=adapters, enable_schedules=True, hold_open=True
        )
        _permit(engine)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.oracle.store.global_value("permit") == "yes")
            first = engine.oracle.store.job["A"]
            assert [(at, job) for at, job, _ in engine.upcoming_schedule()] == [
                (DUE, "A"),
                (DUE, "B"),
            ]
            clock.at = DUE
            _kick(engine, DUE, "two jobs due")
            await _wait(loop, lambda: engine.oracle.store.job["B"].status == "SUCCESS")
            halted = engine.oracle.store.job["A"]
            fault = halted.schedule_halt
            assert fault is not None and fault.site.operation == "start"
            assert fault.site.job == "A" and fault.site.occurrence == first.schedule.pending
            assert fault.site.start_phase == (
                "apply" if calculation in ("relay", "write", "deadline") else calculation
            )
            assert fault.site.boundary == DUE and not fault.site.inclusive
            assert "KeyError" in fault.cause and FAULT in fault.cause
            assert halted.schedule.pending is None
            assert halted.state_rev == first.state_rev + 1
            _assert_never_started(engine, short_root, first)
            if calculation == "write":
                for invariant in (StatechartError("damaged chart"), MemoryError("out of memory")):

                    def fatal_write(*args, **kwargs):
                        raise invariant

                    with monkeypatch.context() as scoped:
                        scoped.setattr(RuntimeState, "start_run", fatal_write)
                        with pytest.raises(StatechartError) as failed:
                            engine.oracle.qualify_schedule_release("A", clock.at)
                        cause = (
                            failed.value.original
                            if isinstance(failed.value, ScheduleAbort)
                            else failed.value
                        )
                        assert cause is invariant
                    assert engine.oracle.store.job["A"] == halted
        finally:
            await _close(engine, loop)
        assert capsys.readouterr().err.count("job A halted") == 1
        assert evaluated

        mode = "replay"
        replayed = Oracle(catalog)
        replay_inputs(replayed, read_journal(root))
        assert replayed.store.job["A"] == halted
        assert replayed.store.job["B"].status == "SUCCESS"

        engine = await resume_run(
            catalog, root, clock=clock, adapters=adapters, enable_schedules=True, hold_open=True
        )
        server = ControlServer(engine, root / "control.sock")
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))

        async def status():
            return (await client.request({"cmd": "status", "job": "A"}))["jobs"]["A"]

        async def send(verb, request_id):
            row = await status()
            return await client.request(
                command(
                    verb,
                    {"job": "A"},
                    key="job:A",
                    revision=row["state_rev"],
                    baseline_id=engine.baseline_id,
                    request_id=request_id,
                )
            )

        try:
            await server.start()
            await _wait(loop, lambda: engine.recovery is None)
            assert engine.oracle.store.job["A"] == halted
            assert (await status())["schedule_halt"] == fault.model_dump(mode="json")
            hold = await send("ON_HOLD", "hold A")
            assert hold["ok"], hold
            held = engine.oracle.store.job["A"]
            assert held.on_hold and held.schedule_halt == fault

            mode = "broken"
            calls = len(evaluated)
            failed = await send("CLEAR_SCHEDULE_FAULT", "failed clear")
            assert failed["code"] == "schedule_fault_unresolved"
            assert set(evaluated[calls:]) == {clock.at}
            assert engine.oracle.store.job["A"] == held

            mode = "fixed"
            calls = len(evaluated)
            clock.at = NEXT + timedelta(minutes=1)
            _kick(engine, clock.at, "past a missed slot")
            await _wait(
                loop, lambda: engine.oracle.store.global_value("kick") == "past a missed slot"
            )
            assert engine.oracle.store.job["A"] == held
            assert len(evaluated) == calls

            assert (await send("CLEAR_SCHEDULE_FAULT", "successful clear"))["ok"]
            assert set(evaluated[calls:]) == {clock.at}
            released = engine.oracle.store.job["A"]
            assert released.on_hold and released.schedule_halt is None
            assert released.schedule.pending.due == LATER_SLOT
            assert released.state_rev == held.state_rev + 1
            _assert_never_started(engine, short_root, first)
            assert (await send("OFF_HOLD", "remove hold"))["ok"]
            _assert_never_started(engine, short_root, first)

            clock.at = LATER_SLOT
            _kick(engine, LATER_SLOT, "later eligible slot")
            await _wait(loop, lambda: engine.oracle.store.job["A"].status == "SUCCESS")
            return fault, oracle_rows(engine.oracle)
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    if calculation == "condition":
        monkeypatch.setattr(Oracle, "_cond_true", checked_condition)
    elif calculation == "window":
        monkeypatch.setattr(Oracle, "_window_side", checked_window)
    elif calculation == "verdict":
        monkeypatch.setattr(job_chart, "start_verdict", checked_verdict)
    elif calculation == "admission":
        admit = Oracle._admissible

        def checked_admission(self, job_ir, *args, **kwargs):
            if job_ir.name == "A":
                check(self._now)
            return admit(self, job_ir, *args, **kwargs)

        monkeypatch.setattr(Oracle, "_admissible", checked_admission)
    else:
        cls, name = {
            "write": (RuntimeState, "start_run"),
            "relay": (Oracle, "_attempt_root"),
            "deadline": (Oracle, "_tick_deadline"),
        }[calculation]
        original = getattr(cls, name)

        def checked_apply(self, job, *args, **kwargs):
            result = original(self, job, *args, **kwargs)
            if job == "A" and (calculation != "relay" or kwargs.get("source") == "scheduler"):
                check(clock.at if calculation == "write" else self._now)
            return result

        monkeypatch.setattr(cls, name, checked_apply)
    fault, final = asyncio.run(run())
    assert "job A halted" not in capsys.readouterr().err
    assert (short_root / "B.effect").read_text() == "B\n"
    assert (short_root / "A.effect").read_text() == "A\n"

    log = read_journal(root)
    ticks = [r for r in log if r.get("kind") == "STARTJOB"]
    assert [(r["at"], r["payload"]["job"], r["source"]) for r in ticks] == [
        (DUE.isoformat(), "A", "scheduler"),
        (DUE.isoformat(), "B", "scheduler"),
        (LATER_SLOT.isoformat(), "A", "scheduler"),
    ]
    assert [(r["job"], r["run_number"]) for r in log if r["rec"] == "dispatch"] == [
        ("B", 1),
        ("A", 1),
    ]
    [decision] = [r for r in log if r.get("schedule_faults")]
    assert decision["schedule_faults"] == [fault.model_dump(mode="json")]
    assert decision["index"] == ticks[0]["seq"]
    [release] = [r["schedule_release"] for r in log if "schedule_release" in r]
    assert release["fault"] == fault.model_dump(mode="json")
    assert release["due"] == LATER_SLOT.isoformat()
    if calculation == "condition":
        for change, message in (
            ({"apply_verdict": "admit"}, "requires its selected verdict"),
            ({"start_phase": None}, "requires its calculation phase"),
            ({"occurrence": None}, "requires its consumed occurrence"),
        ):
            with pytest.raises(ValidationError, match=message):
                ScheduleFault.model_validate(
                    fault.model_dump() | {"site": fault.site.model_dump() | change}
                )
        for change, message in (
            ("position", "does not match"),
            ("revision", "wrong tick revision"),
        ):
            damaged = deepcopy(log)
            for record in damaged:
                if change == "position" and record.get("schedule_faults"):
                    record["schedule_faults"][0]["position"] += 1
                if (
                    change == "revision"
                    and record.get("seq") == ticks[0]["seq"]
                    and "schedule" in record
                ):
                    record["schedule"]["revision"] += 1
            with pytest.raises(StatechartError, match=message):
                replay_inputs(Oracle(catalog), damaged)
        before = deepcopy(log)
        bad_decision = next(row for row in before if row.get("schedule_faults"))
        del bad_decision["schedule_halts"], bad_decision["schedule_faults"]
        mode = "broken"
        with pytest.raises(StatechartError, match="has no receipt"):
            replay_inputs(Oracle(catalog), before)
        tick = ScheduleTick.model_validate(ticks[0]["schedule"])
        with pytest.raises(StatechartError, match="does not own the consumed occurrence"):
            Oracle(catalog).halt_scheduled_start(tick, fault)
    mode = "replay final"
    with closing(open_reader(root)) as store:
        assert store.meta()["state_version"] == "30"
        assert oracle_rows(replay_store(store, where="scheduled start fault").oracle) == final


@pytest.mark.parametrize(
    ("site", "fault_type"),
    [
        pytest.param("shared read", KeyError, id="shared-read"),
        pytest.param("shared read", StatechartError, id="statechart-error-in-read"),
        pytest.param("shared write", AssertionError, id="invariant-in-write"),
        pytest.param("verdict", AssertionError, id="assertion-in-verdict"),
        pytest.param("verdict", StatechartError, id="statechart-error-in-verdict"),
    ],
)
def test_shared_and_invariant_faults_stop_before_admission(
    tmp_path, monkeypatch, capsys, site, fault_type
):
    catalog = _catalog(tmp_path)
    root = tmp_path / "run"
    clock = Wall()
    adapters = {"CMD": FakeAdapter()}
    start = RuntimeState.start_run
    read = RuntimeState.global_value
    verdict = job_chart.start_verdict
    fault = fault_type(FAULT)
    tried = []

    def broken_start(self, job, *, cause, box, is_box):
        start(self, job, cause=cause, box=box, is_box=is_box)
        tried.append((job, self.job[job].run_number))
        raise fault

    def broken_read(self, name):
        if name == "permit":
            tried.append((name, read(self, name)))
            raise fault
        return read(self, name)

    def broken_verdict(ctx):
        if ctx.key == "job:A" and ctx.event.payload.scheduled:
            tried.append((ctx.key, ctx.event.payload.scheduled))
            raise fault
        return verdict(ctx)

    async def run():
        engine = start_run(catalog, root, clock=clock, adapters=adapters, enable_schedules=True)
        _permit(engine)
        try:
            await engine.run_until_quiescent(OPEN)
            assert [(at, job) for at, job, _ in engine.upcoming_schedule()] == [
                (DUE, "A"),
                (DUE, "B"),
            ]
            before = read_journal(root), engine.frontiers, oracle_rows(engine.oracle)
            if site == "shared read":
                monkeypatch.setattr(RuntimeState, "global_value", broken_read)
                expected = ("permit", "yes")
            elif site == "shared write":
                monkeypatch.setattr(RuntimeState, "start_run", broken_start)
                expected = ("A", 1)
            else:
                monkeypatch.setattr(job_chart, "start_verdict", broken_verdict)
                expected = ("job:A", True)
            clock.at = DUE
            with pytest.raises(fault_type) as caught:
                await engine.run_until_quiescent(DUE)
            assert caught.value is fault is engine.failure.cause
            assert tried == [expected]
            assert (read_journal(root), engine.frontiers, oracle_rows(engine.oracle)) == before
            assert not engine.dispatches and not engine.quarantined
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())
    assert "halted" not in capsys.readouterr().err
