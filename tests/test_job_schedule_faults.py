"""Job-owned calendar refusals through native v30 admission and replay."""

from __future__ import annotations

import asyncio
import shlex
import traceback
from contextlib import closing, suppress
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from reload_fixtures import prepare_estate, write_config

from dsl41 import main_config
from dsl41.autocal import CalendarRuleError, CompiledCalendar
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleResume, ScheduleTick
from dsl41.job_timer import JobTimer, JobTimerError
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event, RuntimeState
from dsl41.reload_plan import reread
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter, LocalCommandAdapter
from dsl41.runner_admission import Applied, Attempt, trial_apply
from dsl41.runner_clock import RealClock, VirtualClock
from dsl41.runner_control import ControlServer
from dsl41.runner_journal import (
    Journal,
    open_reader,
    oracle_rows,
    read_attempts,
    read_journal,
    read_records,
    replay_inputs,
    replay_store,
)
from dsl41.runner_preflight import preflight
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_startup import resume_run, start_run
from dsl41.runner_store import MemoryStore
from dsl41.runner_update import UpdateRequest
from dsl41.state_machine import StatechartError

if TYPE_CHECKING:
    from pathlib import Path

OPEN = datetime(2027, 3, 11, 7, 59)
DUE = datetime(2027, 3, 11, 8)
B_DUE = DUE + timedelta(minutes=1)
NEXT = DUE + timedelta(days=1)


class Wall(RealClock):
    def __init__(self) -> None:
        self.at = OPEN

    def now(self) -> datetime:
        return self.at


def _source(root: Path, *, flow: str = "tick", faulty: bool = True, b_slot=B_DUE) -> str:
    first = date(2029, 4, 15)
    days = 368 if faulty else 1
    holidays = "\n".join(f"{first + timedelta(days=n):%m/%d/%Y}" for n in range(days))
    a = shlex.quote(str(root / "A.effect"))
    b = shlex.quote(str(root / "B.effect"))
    gate = 'condition: v(permit) = "yes"\n' if flow == "tick" else ""
    long_running = "; exec /bin/sleep 30" if flow in ("foreign", "live") else ""
    limit = "term_run_time: 1\n" if flow == "foreign" else ""
    return (
        f"insert_job: A\njob_type: c\ncommand: echo A >> {a}{long_running}\nmachine: localhost\n"
        f'{gate}{limit}date_conditions: 1\nrun_calendar: daily\nstart_times: "08:00"\n\n'
        f"insert_job: B\njob_type: c\ncommand: echo B >> {b}\nmachine: localhost\n"
        "date_conditions: 1\nrun_calendar: b_day\n\n"
        f"calendar: b_day\n{b_slot:%m/%d/%Y %H:%M}\n\n"
        f"calendar: holidays\n{holidays}\n\n"
        "extended_calendar: daily\nholcal: holidays\nholiday: W\nworkday: all\ncondition: DAILY\n"
    )


def _estate(root: Path, **options):
    return lower_source(_source(root, **options))


async def _wait(loop, predicate):
    async with asyncio.timeout(10):
        while not predicate():
            if loop.done():
                await loop
                raise AssertionError("the engine left before the expected observation")
            await asyncio.sleep(0.005)


async def _close(engine, loop):
    if not loop.done():
        loop.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await loop
    await engine.shutdown()
    engine.journal.close()


def _kick(engine, at, value):
    engine.inject(Event(at=at, kind="SET_GLOBAL", payload={"name": "kick", "value": value}))


def _row(engine, job):
    return engine.oracle.store.job[job]


def _fault_decision(log):
    [result] = [record for record in log if record.get("schedule_halts")]
    [fault] = result["schedule_faults"]
    assert result["schedule_halts"] == ["A"]
    assert fault["site"]["job"] == "A"
    assert "found no valid day within a year" in fault["cause"]
    return result, fault


def _repaired_timer(monkeypatch):
    next_due = JobTimer.next

    def repaired(self, at, *, inclusive=False):
        if self.spec.times == ((8, 0),) and at == DUE and not inclusive:
            return NEXT
        return next_due(self, at, inclusive=inclusive)

    monkeypatch.setattr(JobTimer, "next", repaired)


@pytest.mark.parametrize("flow", ["tick", "outcome", "foreign"])
def test_sem38_native_wrapper_and_exact_fault_owner(tmp_path, flow, monkeypatch, capsys):
    catalog = _estate(tmp_path, flow=flow)
    root = tmp_path / "run"

    async def run():
        assert not [item for item in preflight(catalog, start=OPEN) if item.severity == "ERROR"]
        wall = Wall()
        adapter = LocalCommandAdapter(grace_seconds=1)
        engine = start_run(
            catalog,
            root,
            clock=wall,
            adapters={"CMD": adapter},
            scheduler=Scheduler(catalog, start=OPEN),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: _row(engine, "A").schedule is not None)
            assert engine.take_snapshot() > 0
            wall.at = DUE
            _kick(engine, DUE, "a")
            if flow == "foreign":
                await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
                assert _row(engine, "A").status == "RUNNING"
            else:
                await _wait(loop, lambda: _row(engine, "A").schedule_halt is not None)

            wall.at = B_DUE
            if flow == "foreign":
                engine.inject(
                    Event(at=B_DUE, kind="STARTJOB", payload={"job": "B"}), source="control"
                )
            else:
                _kick(engine, B_DUE, "b")
            await _wait(loop, lambda: _row(engine, "B").status == "SUCCESS")
            if flow == "foreign":

                def observed_stop():
                    return any(
                        rec.kind == "outcome" and rec.payload["job"] == "A"
                        for _, rec in engine.journal.store.read_from(0)
                    )

                await _wait(loop, observed_stop)
            row = _row(engine, "A")
            assert row.schedule_halt is not None and row.schedule.pending is None
            assert _row(engine, "B").schedule_halt is None
            assert _row(engine, "B").schedule.pending is None  # ordinary finite calendar exhaustion
            assert (
                row.status
                == {"tick": "INACTIVE", "outcome": "SUCCESS", "foreign": "TERMINATED"}[flow]
            )

            engine.inject(
                Event(at=B_DUE, kind="SET_GLOBAL", payload={"name": "permit", "value": "yes"})
            )
            await _wait(loop, lambda: "permit" in engine.oracle.store.globals_)
            assert _row(engine, "A").run_number == int(flow != "tick")
            engine.inject(Event(at=B_DUE, kind="ON_HOLD", payload={"job": "A"}))
            engine.inject(Event(at=B_DUE, kind="FORCE_STARTJOB", payload={"job": "A"}))
            await _wait(
                loop,
                lambda: any(
                    decision.code == "schedule_halted"
                    for decision in engine.decisions._results.values()
                ),
            )
            assert _row(engine, "A").on_hold and _row(engine, "A").run_number == int(flow != "tick")
            return oracle_rows(engine.oracle)
        finally:
            await _close(engine, loop)

    final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == 1
    log = read_journal(root)
    result, fault = _fault_decision(log)
    [deciding] = [record for record in log if record.get("seq") == result["index"]]
    assert deciding["payload"]["job"] == ("B" if flow == "foreign" else "A")
    assert result["decision"] == "applied"
    assert fault["site"]["operation"] == ("busy" if flow == "foreign" else "rearm")
    assert (
        len([record for record in log if record.get("job") == "B" and record["rec"] == "dispatch"])
        == 1
    )
    assert (tmp_path / "B.effect").read_text() == "B\n"
    if flow == "tick":
        assert not (tmp_path / "A.effect").exists()
        assert fault["site"]["occurrence"] == deciding["schedule"]["occurrence"]
    else:
        assert (tmp_path / "A.effect").read_text() == "A\n"
        outcomes = [raw for _, raw in read_records(root) if raw.kind == "outcome"]
        [a] = [raw for raw in outcomes if raw.payload["job"] == "A"]
        assert a.payload.get("cause") == ("oracle_kill" if flow == "foreign" else None)
        assert a.payload["status"]["wrapper_outcome"] == (
            "terminated" if flow == "foreign" else "exited"
        )

    _repaired_timer(monkeypatch)
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="fault replay").oracle) == final
    assert "job A halted" not in capsys.readouterr().err


def _virtual(catalog, *, adapters=None):
    return Engine(
        catalog,
        clock=VirtualClock(OPEN),
        adapters=adapters or {"CMD": FakeAdapter()},
        journal=Journal(MemoryStore()),
        scheduler=Scheduler(catalog, start=OPEN),
    )


def test_trial_is_discardable_and_replay_requires_exact_receipts(tmp_path, monkeypatch, capsys):
    catalog = _estate(tmp_path)

    async def run():
        engine = _virtual(catalog)
        try:
            await engine.run_until_quiescent(OPEN)
            before = oracle_rows(engine.oracle)
            a = _row(engine, "A")
            tick = ScheduleTick(job="A", revision=a.state_rev, occurrence=a.schedule.pending)
            attempt = Attempt(
                at=DUE,
                index=2,
                request_id="engine:2",
                fingerprint="trial",
                kind="STARTJOB",
                payload={"job": "A"},
                source="scheduler",
                schedule=tick,
            )
            checks = []
            next_due = JobTimer.next

            def record_timer(self, at, *, inclusive=False):
                if at == DUE:
                    checks.append(self)
                return next_due(self, at, inclusive=inclusive)

            monkeypatch.setattr(JobTimer, "next", record_timer)
            trial = trial_apply(engine.oracle, attempt)
            assert isinstance(trial, Applied)
            assert oracle_rows(engine.oracle) == before
            assert "halted" not in capsys.readouterr().err
            await engine.run_until_quiescent(DUE)
            log = read_journal(engine.journal.store)
            _, actual = _fault_decision(log)
            [proof] = trial.result.schedule_faults
            assert actual == proof.model_dump(mode="json")
            assert len(checks) == 3 and len({id(timer) for timer in checks}) == 3
            return log
        finally:
            await engine.shutdown()

    log = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == 1
    _repaired_timer(monkeypatch)
    repaired = Oracle(catalog)
    replay_inputs(repaired, log)
    assert repaired.store.job["A"].schedule_halt is not None
    for variant, failure, match in (
        ("missing", ValueError, "no matching fault receipt"),
        ("owner", StatechartError, "does not match"),
        ("extra", StatechartError, "unused"),
    ):
        changed = deepcopy(log)
        result, fault = _fault_decision(changed)
        if variant == "missing":
            result.pop("schedule_faults")
        elif variant == "owner":
            fault["site"]["job"] = "B"
            result["schedule_halts"] = ["B"]
        else:
            result["schedule_faults"].append({**fault, "position": fault["position"] + 1})
            result["schedule_halts"].append("A")
        with pytest.raises(failure, match=match):
            replay_inputs(Oracle(catalog), changed)


@pytest.mark.parametrize(
    ("owner", "method", "error_type"),
    [(JobTimer, "count", JobTimerError), (CompiledCalendar, "days_between", CalendarRuleError)],
)
def test_unknown_timer_error_in_external_b_input_preserves_prefix(
    tmp_path, monkeypatch, capsys, owner, method, error_type
):
    catalog = _estate(tmp_path, flow="foreign")
    fault = error_type("unexpected base-class exception from recurrence")

    def unexpected(self, *args, **kwargs):
        raise fault

    async def run():
        engine = _virtual(catalog, adapters={"CMD": FakeAdapter(park={"A"})})
        try:
            await engine.run_until_quiescent(DUE)
            assert _row(engine, "A").status == "RUNNING"
            before = oracle_rows(engine.oracle)
            records = list(engine.journal.store.read_from(0))
            monkeypatch.setattr(owner, method, unexpected)
            engine.inject(Event(at=B_DUE, kind="STARTJOB", payload={"job": "B"}), source="control")
            with pytest.raises(error_type) as caught:
                await engine.run_until_quiescent(B_DUE)
            assert caught.value is fault is engine.failure.cause
            assert "in unexpected" in "".join(traceback.format_exception(fault))
            assert fault.__cause__ is None and fault.__context__ is None
            assert list(engine.journal.store.read_from(0)) == records
            assert oracle_rows(engine.oracle) == before
            assert not engine.refused_inputs and not engine.quarantined
        finally:
            await engine.shutdown()

    asyncio.run(run())
    assert "job A halted" not in capsys.readouterr().err


def test_shared_failure_after_provisional_reservation_preserves_prefix(monkeypatch, capsys):
    catalog = lower_source(
        "insert_resource: R\nres_type: R\namount: 1\n\n"
        "insert_job: B\njob_type: c\ncommand: true\nresources: (R, QUANTITY=1, FREE=Y)\n"
    )
    reserve = RuntimeState.reserve
    fault = StatechartError("shared invariant after acquisition")
    invested = []

    def broken_resource(self, job, reservations):
        reserve(self, job, reservations)
        invested.append(self.job[job].reservations)
        raise fault

    async def run():
        engine = _virtual(catalog)
        try:
            await engine.run_until_quiescent(OPEN)
            before = oracle_rows(engine.oracle)
            records = list(engine.journal.store.read_from(0))
            monkeypatch.setattr(RuntimeState, "reserve", broken_resource)
            engine.inject(
                Event(at=DUE, kind="FORCE_STARTJOB", payload={"job": "B"}), source="control"
            )
            with pytest.raises(StatechartError) as caught:
                await engine.run_until_quiescent(DUE)
            assert caught.value is fault is engine.failure.cause
            assert "in broken_resource" in "".join(traceback.format_exception(fault))
            assert len(invested) == 1 and len(invested[0]) == 1
            assert list(engine.journal.store.read_from(0)) == records
            assert oracle_rows(engine.oracle) == before
            assert not engine.dispatches and not engine.quarantined and not engine.refused_inputs
        finally:
            await engine.shutdown()

    asyncio.run(run())
    assert "halted" not in capsys.readouterr().err


@pytest.mark.parametrize("edge", ["before", "after"])
def test_actual_outcome_halt_survives_both_commit_edges(tmp_path, monkeypatch, capsys, edge):
    catalog = _estate(tmp_path, flow="outcome")
    root = tmp_path / "run"
    clock = Wall()
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}

    class Cut(RuntimeError):
        pass

    append = Journal.admission

    def cut(self, attempt, result, *also, **options):
        if not result.schedule_faults:
            return append(self, attempt, result, *also, **options)
        assert attempt.kind == "STATUS" and attempt.payload["job"] == "A"
        assert "job A halted" not in capsys.readouterr().err
        if edge == "after":
            append(self, attempt, result, *also, **options)
        raise Cut("at schedule halt commit")

    async def run():
        engine = start_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=OPEN),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: _row(engine, "A").schedule is not None)
            engine.take_snapshot()
            with monkeypatch.context() as scoped:
                scoped.setattr(Journal, "admission", cut)
                clock.at = DUE
                _kick(engine, DUE, "a")
                with pytest.raises(Cut, match="schedule halt commit"):
                    await asyncio.wait_for(loop, 10)
        finally:
            await _close(engine, loop)
        assert "job A halted" not in capsys.readouterr().err
        assert sum(bool(rec.get("schedule_halts")) for rec in read_journal(root)) == int(
            edge == "after"
        )
        assert (tmp_path / "A.effect").read_text() == "A\n"

        engine = await resume_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=DUE),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: _row(engine, "A").schedule_halt is not None)
            await _wait(
                loop,
                lambda: any(
                    isinstance(attempt.schedule, ScheduleResume) and not attempt.schedule.genesis
                    for attempt in read_attempts(read_journal(engine.journal.store))
                ),
            )
            assert _row(engine, "A").status == "SUCCESS"
            query = ControlServer(engine, root / "unused.sock")
            reply = query._status({"job": "A"})["jobs"]["A"]
            assert reply["schedule_halt"]["site"]["job"] == "A"
            assert query._explain({"job": "A"})["disposition"] == "halted"
            clock.at = B_DUE
            _kick(engine, B_DUE, "b")
            await _wait(loop, lambda: _row(engine, "B").status == "SUCCESS")
            engine.take_snapshot()
            return oracle_rows(engine.oracle)
        finally:
            await _close(engine, loop)

    final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == int(edge == "before")
    assert (tmp_path / "A.effect").read_text() == "A\n"
    assert (tmp_path / "B.effect").read_text() == "B\n"
    log = read_journal(root)
    _fault_decision(log)
    [a_outcome] = [
        rec for _, rec in read_records(root) if rec.kind == "outcome" and rec.payload["job"] == "A"
    ]
    assert a_outcome.payload["status"]["exit_code"] == 0
    _repaired_timer(monkeypatch)
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="snapshot halt").oracle) == final


def test_resume_halts_only_the_owner_and_discards_partial_downtime(tmp_path, capsys):
    b_slot = B_DUE + timedelta(minutes=1)
    catalog = _estate(tmp_path, b_slot=b_slot)
    root = tmp_path / "run"

    async def run():
        clock = Wall()
        adapters = {"CMD": FakeAdapter()}
        engine = start_run(
            catalog, root, clock=clock, adapters=adapters, scheduler=Scheduler(catalog, start=OPEN)
        )
        try:
            await engine.run_until_quiescent(OPEN)
            engine.take_snapshot()
            assert _row(engine, "A").schedule.pending.due == DUE
        finally:
            await engine.shutdown()
            engine.journal.close()
        clock.at = B_DUE
        engine = await resume_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=B_DUE),
        )
        try:
            await engine.run_until_quiescent(B_DUE)
            a = _row(engine, "A")
            assert a.schedule_halt.site.through == B_DUE
            assert a.schedule.boundary == OPEN and a.schedule.pending is None
            assert not a.armed and not a.run_number
            assert _row(engine, "B").schedule.pending.due == b_slot
            log = read_journal(engine.journal.store)
            result, fault = _fault_decision(log)
            assert fault["site"]["operation"] == "downtime"
            assert not result.get("schedule_settlements")
            assert any(
                rec.get("seq") == result["index"] and rec["schedule"]["action"] == "resume"
                for rec in log
            )
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == 1


@pytest.mark.parametrize("unexpected", [False, True])
def test_update_rearms_under_its_own_receipt_or_stops(tmp_path, monkeypatch, capsys, unexpected):
    work = tmp_path / "estate"
    write_config(work)
    source = work / "jobs.jil"
    source.write_text(_source(tmp_path, faulty=False))
    before = prepare_estate(work)
    root = tmp_path / "run"
    original = JobTimer.next
    fault = JobTimerError("unexpected update recurrence")

    def broken_swap(self, at, *, inclusive=False):
        if self.spec.times == ((8, 0),) and at == DUE and not inclusive:
            raise fault
        return original(self, at, inclusive=inclusive)

    async def run():
        clock = Wall()
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters={"CMD": FakeAdapter()},
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
        )
        try:
            await engine.run_until_quiescent(OPEN)
            b = _row(engine, "B")
            existing = list(engine.journal.store.read_from(0))
            source.write_text(_source(tmp_path))
            candidate = prepare_estate(work)
            plan = reread(engine.update.live(), root / "plans", candidate=candidate)
            if unexpected:
                monkeypatch.setattr(JobTimer, "next", broken_swap)
            clock.at = DUE
            answer = engine.request_update(UpdateRequest(plan.token, 1, engine.baseline_id, "edit"))
            if unexpected:
                with pytest.raises(JobTimerError) as caught:
                    await engine.run_until_quiescent(DUE)
                assert caught.value is fault is engine.failure.cause
                assert "in broken_swap" in "".join(traceback.format_exception(fault))
                assert not fault.__cause__ and not fault.__context__
                assert list(engine.journal.store.read_from(0)) == existing
                assert not engine.dispatches
                answer.cancel()
                return None
            await engine.run_until_quiescent(DUE)
            assert answer.result().code is None and engine.config_rev == 2
            a = _row(engine, "A")
            assert a.schedule_halt is not None and a.schedule.pending is None
            assert _row(engine, "B") == b
            source.write_text(_source(tmp_path).replace("command: echo B", "command: echo B2"))
            change = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            updated = engine.request_update(
                UpdateRequest(change.token, 2, engine.baseline_id, "other")
            )
            await engine.run_until_quiescent(DUE)
            assert updated.result().code is None and engine.config_rev == 3
            assert _row(engine, "A") == a
            log = read_journal(engine.journal.store)
            result, saved = _fault_decision(log)
            assert result["rec"] == "segment" and result["rev"] == 2
            assert saved["site"]["operation"] == "rearm"
            return oracle_rows(engine.oracle)
        finally:
            await engine.shutdown()
            engine.journal.close()

    final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == int(not unexpected)
    if not unexpected:
        _repaired_timer(monkeypatch)
        with closing(open_reader(root)) as store:
            assert oracle_rows(replay_store(store, where="swap halt").oracle) == final


def test_calendar_swap_halts_a_live_job_and_completes_its_exact_stop(tmp_path, monkeypatch, capsys):
    work = tmp_path / "estate"
    write_config(work)
    source = work / "jobs.jil"
    b_slot = B_DUE + timedelta(minutes=1)
    source.write_text(_source(tmp_path, flow="live", b_slot=b_slot))
    before = prepare_estate(work)
    root = tmp_path / "run"

    async def run():
        clock = Wall()
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters={"CMD": LocalCommandAdapter(grace_seconds=1)},
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: _row(engine, "A").schedule is not None)
            clock.at = DUE
            _kick(engine, DUE, "a")
            await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
            before_attempt = engine.dispatches["A"]["attempt"]
            source.write_text(_source(tmp_path, flow="live", faulty=False, b_slot=b_slot))
            plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            clock.at = B_DUE
            answer = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "corrected-calendar")
            )
            assert answer.code is None
            body = await answer.applied
            assert body["stopped"] == [["A", "complete"]]
            assert _row(engine, "A").schedule_halt.site.operation == "swap"
            assert _row(engine, "A").schedule.boundary == DUE
            assert _row(engine, "B").schedule.pending.due == b_slot
            await _wait(loop, lambda: _row(engine, "A").status == "TERMINATED")
            assert not _row(engine, "A").on_hold
            assert _row(engine, "A").run_number == 1
            clock.at = b_slot
            _kick(engine, b_slot, "b")
            await _wait(loop, lambda: _row(engine, "B").status == "SUCCESS")
            return before_attempt, oracle_rows(engine.oracle)
        finally:
            await _close(engine, loop)

    attempt, final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == 1
    rows = [r for _, r in read_records(root) if r.kind == "outcome" and r.payload["job"] == "A"]
    [a] = rows
    assert a.payload["attempt"] == attempt
    assert a.payload["cause"] == "update_stop"
    assert a.payload["status"]["wrapper_outcome"] == "terminated"
    raw = [rec for _, rec in read_records(root)]
    [a_opened] = [r for r in raw if r.kind == "dispatch" and r.payload["job"] == "A"]
    assert a_opened.payload["ordinal"] == 1
    [completed] = [
        r.payload
        for r in raw
        if r.kind == "follow_up"
        and r.payload["attempt"] == attempt
        and r.payload["event"] == "plan"
    ]
    assert completed["plan"] == "complete" and completed["steps"][0]["step"] == "feed"
    assert (tmp_path / "A.effect").read_text() == "A\n"
    assert (tmp_path / "B.effect").read_text() == "B\n"
    _repaired_timer(monkeypatch)
    with closing(open_reader(root)) as store:
        replayed = replay_store(store, where="live swap and stop")
        assert oracle_rows(replayed.oracle) == final
        assert not replayed.replay.unended
    assert "job A halted" not in capsys.readouterr().err
