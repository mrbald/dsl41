"""Typed schedule faults, first stops and operator release through the actual runner."""

from __future__ import annotations

import asyncio
import shlex
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from reload_fixtures import prepare_estate, write_config
from store_surgery import delete as delete_journal_rows
from test_job_schedule_faults import (
    B_DUE,
    DUE,
    NEXT,
    OPEN,
    Wall,
    _close,
    _estate,
    _kick,
    _source,
    _wait,
)

from dsl41 import main_config
from dsl41.autocal import CalendarRuleError, CompiledCalendar
from dsl41.canon import canonical_bytes, decode
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleState
from dsl41.job_timer import JobTimer
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event, JobRuntime
from dsl41.reload_plan import reread
from dsl41.runner import Engine
from dsl41.runner_adapters import Launch, LocalCommandAdapter
from dsl41.runner_admission import AdmissionRefused, Attempt, Envelope, apply_attempt
from dsl41.runner_clock import RealClock
from dsl41.runner_control import ControlClient, ControlServer, command
from dsl41.runner_journal import (
    OpenAttempt,
    OpenPlan,
    OpenTable,
    StoredStateRefused,
    decode_snapshot,
    open_reader,
    oracle_rows,
    read_journal,
    read_offline,
    read_records,
    read_snapshot,
    read_tail,
    replay_inputs,
    replay_store,
)
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_startup import resume_run, start_run
from dsl41.runner_store import MemoryStore
from dsl41.runner_update import EngineUpdate, UpdateRequest
from dsl41.state_machine import StatechartError


class Cut(RuntimeError):
    """The fault injector models a process exit at a named durability boundary."""


def rows(root, kind):
    return [(seq, record.payload) for seq, record in read_records(root) if record.kind == kind]


def test_optional_schedule_round_trips_with_both_legacy_absent_shapes():
    assert "schedule" not in JobRuntime().model_dump(mode="json")
    assert JobRuntime.model_validate({}) == JobRuntime.model_validate({"schedule": None})
    scheduled = JobRuntime(schedule=ScheduleState(boundary=DUE))
    assert JobRuntime.model_validate(scheduled.model_dump(mode="json")) == scheduled


def test_clear_requires_the_control_revision_for_the_addressed_job(short_root):
    catalog = lower_source("insert_job: A\njob_type: c\ncommand: true\nmachine: localhost\n")
    root = short_root / "run"

    async def run():
        engine = start_run(
            catalog,
            root,
            clock=Wall(),
            adapters={"CMD": LocalCommandAdapter()},
            hold_open=True,
        )
        event = Event(at=OPEN, kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"})
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            current = (await client.request({"cmd": "status", "job": "A"}))["jobs"]["A"]
            key, revision = "job:A", current["state_rev"]
            before = engine.journal.last_seq
            with pytest.raises(AdmissionRefused) as absent:
                engine.inject(event)
            assert absent.value.code == "expect_required"
            for expect, source in (({}, "control"), ({key: revision}, "adapter")):
                with pytest.raises(AdmissionRefused) as wrong:
                    await engine.submit(
                        event, Envelope(request_id=source, expect=expect), source=source
                    )
                assert wrong.value.code == "expect_required"
            framed = command(
                event.kind,
                event.payload,
                key=key,
                revision=revision,
                baseline_id=engine.baseline_id,
                request_id="clear healthy",
            )
            without_version = {name: value for name, value in framed.items() if name != "expect"}
            refused = await client.request(without_version)
            assert refused["refused"] and refused["code"] == "expect_required"
            assert engine.journal.last_seq == before
            answer = await client.request(framed)
            assert answer["code"] == "schedule_not_halted" and not answer["revisions"]
            assert (await client.request(framed))["index"] == answer["index"]
            assert engine.oracle.store.job["A"].run_number == 0
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True])
def test_overdue_box_limit_qualifies_a_durable_ended_attempt(tmp_path, monkeypatch, retry):
    catalog = lower_source(
        "insert_job: A\njob_type: b\nterm_run_time: 1\n\n"
        f"insert_job: C\njob_type: c\ncommand: exit {int(retry)}\nmachine: localhost\n"
        f"box_name: A\njob_terminator: y\nn_retrys: {int(retry)}\n"
    )
    wall = Wall()
    wall.at = RealClock().now() - timedelta(minutes=4)
    root = tmp_path / "run"
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
    sent = []
    send = Launch.send
    perform = Engine.perform_plan

    def record_send(self, message):
        sent.append(message)
        return send(self, message)

    def cut(self, attempt):
        if self._plans[attempt].job == "C":
            raise Cut(attempt)
        perform(self, attempt)

    async def run():
        engine = start_run(catalog, root, clock=wall, adapters=adapters, hold_open=True)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "perform_plan", cut)
                engine.inject(Event(at=wall.at, kind="FORCE_STARTJOB", payload={"job": "A"}))
                with pytest.raises(Cut) as caught:
                    await asyncio.wait_for(loop, 10)
            attempt = str(caught.value)
            assert engine.journal.open.plans[attempt].plan == ("rerun" if retry else "complete")
            engine.take_snapshot()
        finally:
            await _close(engine, loop)
        wall.at = RealClock().now() + timedelta(minutes=1)
        recovered = await resume_run(catalog, root, clock=wall, adapters=adapters)
        try:
            await asyncio.wait_for(
                recovered.run_until_quiescent(wall.at + timedelta(milliseconds=100)), 10
            )
            assert recovered.oracle.store.job["A"].status == "TERMINATED"
            assert recovered.oracle.store.job["C"].status == ("TERMINATED" if retry else "SUCCESS")
            assert not recovered.journal.open.plans
            return attempt, oracle_rows(recovered.oracle)
        finally:
            await recovered.shutdown()
            recovered.journal.close()

    monkeypatch.setattr(Launch, "send", record_send)
    attempt, final = asyncio.run(run())
    assert not sent
    assert [item["ordinal"] for _, item in rows(root, "dispatch")] == [1]
    assert [item["status"]["exit_code"] for _, item in rows(root, "outcome")] == [int(retry)]
    assert (
        len(
            [
                item
                for _, item in rows(root, "follow_up")
                if item["attempt"] == attempt and item["event"] == "done"
            ]
        )
        == 1
    )
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="ended attempt").oracle) == final


def test_later_day_resume_keeps_nested_stop_and_its_first_cause(tmp_path, monkeypatch, capsys):
    restart = NEXT
    b_at = NEXT + timedelta(minutes=2)
    source = _source(tmp_path, flow="live", b_slot=b_at)
    member = source.replace(
        "insert_job: A\njob_type: c\n",
        "insert_job: C\njob_type: c\nbox_name: A\njob_terminator: y\n",
        1,
    )
    catalog = lower_source("insert_job: A\njob_type: b\n\n" + member)
    root = tmp_path / "run"
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
    dispatch = Engine._dispatch
    sent = []
    send = Launch.send

    def count_send(self, message):
        sent.append(message)
        return send(self, message)

    def stop_at_commit(self, applied, selected=None):
        if any(fault.site.job == "C" for fault in applied.result.schedule_faults):
            raise Cut("after nested stop admission")
        dispatch(self, applied, selected)

    async def run():
        clock = Wall()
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
            await _wait(loop, lambda: engine.oracle.store.job["C"].schedule is not None)
            engine.inject(Event(at=OPEN, kind="FORCE_STARTJOB", payload={"job": "A"}))
            clock.at = DUE
            _kick(engine, DUE, "member")
            await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
            engine.take_snapshot()
            clock.at = B_DUE
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "_dispatch", stop_at_commit)
                engine.inject(
                    Event(at=B_DUE, kind="KILLJOB", payload={"job": "A", "kill_signals": [15, 9]})
                )
                with pytest.raises(Cut, match="after nested stop admission"):
                    await asyncio.wait_for(loop, 10)
        finally:
            await _close(engine, loop)
        assert capsys.readouterr().err.count("job C halted") == 1
        clock.at = restart
        engine = await resume_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=restart),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.recovery is None)
            assert engine.oracle.store.job["C"].status == "TERMINATED"
            assert engine.oracle.store.job["C"].schedule_halt is not None
            clock.at = b_at
            _kick(engine, b_at, "b")
            await _wait(loop, lambda: engine.oracle.store.job["B"].status == "SUCCESS")
            return oracle_rows(engine.oracle)
        finally:
            await _close(engine, loop)

    monkeypatch.setattr(Launch, "send", count_send)
    final = asyncio.run(run())
    assert not sent
    [stop] = [item for _, item in rows(root, "engine") if item["event"] == "attempt_stop_accepted"]
    assert stop["job"] == "C" and stop["signals"] == [15, 9]
    [child] = [item for _, item in rows(root, "outcome") if item["job"] == "C"]
    assert child["attempt"] == stop["attempt"] and child["cause"] == "oracle_kill"
    assert child["status"]["wrapper_outcome"] == "terminated"
    assert [(item["job"], item["ordinal"]) for _, item in rows(root, "dispatch")] == [
        ("C", 1),
        ("B", 1),
    ]
    assert "job C halted" not in capsys.readouterr().err
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="nested stop").oracle) == final


@pytest.mark.parametrize("empty", [False, True])
def test_operator_clears_repaired_schedule_through_socket(short_root, capsys, empty):
    work = short_root / "estate"
    write_config(work)
    text = work / "jobs.jil"
    text.write_text(_source(short_root))
    before = prepare_estate(work)
    root = short_root / "run"

    async def run():
        clock = Wall()
        adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))

        async def status():
            return (await client.request({"cmd": "status", "job": "A"}))["jobs"]["A"]

        def request(verb, revision, identity):
            return command(
                verb,
                {"job": "A"},
                key="job:A",
                revision=revision,
                baseline_id=engine.baseline_id,
                request_id=identity,
            )

        try:
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule is not None)
            clock.at = DUE
            _kick(engine, DUE, "fault")
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule_halt is not None)
            first = await status()
            old = request("CLEAR_SCHEDULE_FAULT", first["state_rev"] - 1, "stale")
            assert (await client.request(old))["code"] == "precondition_failed"
            refused = request("CLEAR_SCHEDULE_FAULT", first["state_rev"], "still bad")
            negative = await client.request(refused)
            assert negative["code"] == "schedule_fault_unresolved"
            assert (await client.request(refused))["index"] == negative["index"]
            assert (await status())["schedule_halt"] == first["schedule_halt"]
            assert (await client.request(request("ON_HOLD", first["state_rev"], "hold")))["ok"]

            repaired = _source(short_root, faulty=False)
            if empty:
                repaired = repaired.replace(
                    'run_calendar: daily\nstart_times: "08:00"\n\n',
                    "run_calendar: exhausted\n\ncalendar: exhausted\n03/01/2027 08:00\n\n",
                )
            text.write_text(repaired)
            plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            answer = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "repair")
            )
            await answer.applied
            view = await status()
            assert view["on_hold"] and view["schedule_halt"] == first["schedule_halt"]
            release = request("CLEAR_SCHEDULE_FAULT", view["state_rev"], "release")
            accepted = await client.request(release)
            assert accepted["ok"] and (await client.request(release))["index"] == accepted["index"]
            cleared = await status()
            assert cleared["on_hold"] and "schedule_halt" not in cleared
            assert cleared["state_rev"] == view["state_rev"] + 1
            assert engine.oracle.store.job["A"].schedule.due == (None if empty else NEXT)
            assert engine.oracle.store.job["A"].run_number == 0
            if not empty:
                text.write_text(_source(short_root))
                plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
                update = await engine.request_update(
                    UpdateRequest(plan.token, 2, engine.baseline_id, "fault episode two")
                )
                await update.applied
                another = await status()
                assert another["schedule_halt"]["cause"] == first["schedule_halt"]["cause"]
                assert another["state_rev"] == cleared["state_rev"] + 1
                assert (await client.request(release))["index"] == accepted["index"]
                assert (await status())["schedule_halt"] == another["schedule_halt"]
            engine.take_snapshot()
            return oracle_rows(engine.oracle)
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == (1 if empty else 2)
    [release] = [
        item["schedule_release"] for _, item in rows(root, "decision") if "schedule_release" in item
    ]
    assert release["boundary"] == DUE.isoformat()
    assert release["due"] == (None if empty else NEXT.isoformat())
    assert not [item for _, item in rows(root, "dispatch") if item["job"] == "A"]
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="manual release").oracle) == final


def test_later_day_restart_checks_admitted_candidate_at_application(tmp_path, monkeypatch, capsys):
    root = tmp_path / "run"
    work = tmp_path / "estate"
    write_config(work)
    text = work / "jobs.jil"
    b_at = NEXT + timedelta(minutes=2)
    child = "insert_job: C\njob_type: c\ncommand: exec /bin/sleep 30\nmachine: localhost\n\n"
    text.write_text(child + _source(tmp_path, faulty=False, b_slot=b_at))
    before = prepare_estate(work)

    def stop_cut(self, job, cause):
        assert job == "C"
        raise Cut("after candidate intent, before stop delivery")

    async def run():
        clock = Wall()
        adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=OPEN, kind="FORCE_STARTJOB", payload={"job": "C"}))
            await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
            engine.take_snapshot()
            text.write_text(_source(tmp_path, b_slot=b_at))
            plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            with monkeypatch.context() as scoped:
                scoped.setattr(EngineUpdate, "stop_attempt", stop_cut)
                requested = engine.request_update(
                    UpdateRequest(plan.token, 1, engine.baseline_id, "edit")
                )
                with pytest.raises(Cut, match="after candidate intent"):
                    await asyncio.wait_for(loop, 10)
                requested.cancel()
        finally:
            await _close(engine, loop)

        clock.at = NEXT
        candidate = prepare_estate(work)
        engine = await resume_run(
            candidate.catalog,
            root,
            clock=clock,
            adapters=adapters,
            hold_open=True,
            scheduler=Scheduler(candidate.catalog, start=NEXT),
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.recovery is None and engine.config_rev == 2)
            assert engine.oracle.store.job["A"].schedule_halt is not None
            assert "C" not in engine.oracle.store.job
            clock.at = b_at
            _kick(engine, b_at, "B")
            await _wait(loop, lambda: engine.oracle.store.job["B"].status == "SUCCESS")
            return oracle_rows(engine.oracle)
        finally:
            await _close(engine, loop)

    final = asyncio.run(run())
    assert capsys.readouterr().err.count("job A halted") == 1
    [intent] = [item for _, item in rows(root, "config") if item["event"] == "intent"]
    [applied] = [item for _, item in rows(root, "config") if item.get("rev") == 2]
    assert applied["schedule_halts"] == ["A"] and applied["at"] == NEXT.isoformat()
    [child] = [item for _, item in rows(root, "outcome") if item["job"] == "C"]
    assert child["attempt"] == intent["stop"][0]["attempt"] and child["cause"] == "update_stop"
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="accepted candidate").oracle) == final


@pytest.mark.parametrize("during", ["own_tick", "real_resume"])
def test_unexpected_calendar_interpreter_error_keeps_the_prefix(tmp_path, monkeypatch, during):
    catalog = _estate(tmp_path)
    root = tmp_path / "run"
    fault = CalendarRuleError("unexpected compiled calendar failure")
    clock = Wall()
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}

    def broken(self, lo, hi):
        raise fault

    async def run():
        engine = start_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=OPEN),
        )
        try:
            await engine.run_until_quiescent(OPEN)
            before = read_records(root)
            monkeypatch.setattr(CompiledCalendar, "days_between", broken)
            if during == "own_tick":
                clock.at = DUE
                with pytest.raises(CalendarRuleError) as caught:
                    await engine.run_until_quiescent(DUE)
                assert caught.value is fault is engine.failure.cause
                assert read_records(root) == before
                return
        finally:
            await engine.shutdown()
            engine.journal.close()
        clock.at = NEXT
        with pytest.raises(CalendarRuleError) as caught:
            await resume_run(
                catalog,
                root,
                clock=clock,
                adapters=adapters,
                scheduler=Scheduler(catalog, start=NEXT),
            )
        assert caught.value is fault and read_records(root) == before

    asyncio.run(run())


@pytest.mark.parametrize("stale", [False, True])
def test_clear_only_completes_a_qualifying_terminal_step(tmp_path, short_root, monkeypatch, stale):
    work = tmp_path / "estate"
    write_config(work)
    source = work / "jobs.jil"
    source.write_text(_source(tmp_path, flow="live"))
    before = prepare_estate(work)
    root = tmp_path / "run"
    original = Engine.perform_plan
    offered = []
    postponed = []

    def clear_first(self, attempt):
        plan = self._plans[attempt]
        row = self.oracle.store.job["A"]
        if plan.job == "A" and row.schedule_halt is not None and not offered:
            if stale:
                postponed.append(attempt)
                return
            offered.append(
                self.submit(
                    Event(at=self.clock.now(), kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"}),
                    Envelope(request_id="clear with owed result", expect={"job:A": row.state_rev}),
                )
            )
        original(self, attempt)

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
        server = ControlServer(engine, short_root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))

        async def request(verb, payload, name):
            reply = await client.request({"cmd": "status", "job": "A"})
            return await client.request(
                command(
                    verb,
                    {"job": "A"} | payload,
                    key="job:A",
                    revision=reply["jobs"]["A"]["state_rev"],
                    baseline_id=engine.baseline_id,
                    request_id=name,
                )
            )

        try:
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule is not None)
            clock.at = DUE
            _kick(engine, DUE, "A")
            await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
            source.write_text(_source(tmp_path, flow="live", faulty=False))
            plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            clock.at = B_DUE
            update = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "fix")
            )
            await update.applied
            if stale:
                [attempt] = postponed
                override = {"status": "FAILURE"}
                assert (await request("STATUS", override, "raw status"))["code"] == "unknown_verb"
                assert (await request("CHANGE_STATUS", override, "operator override"))["ok"]
                assert (await request("CLEAR_SCHEDULE_FAULT", {}, "clear stale plan"))["ok"]
                assert attempt in engine.journal.open.plans
                original(engine, attempt)
                await _wait(loop, lambda: attempt not in engine.journal.open.plans)
            else:
                await _wait(loop, lambda: bool(offered))
                assert (await offered[0]).decision == "applied"
            assert engine.oracle.store.job["A"].status == ("FAILURE" if stale else "TERMINATED")
            assert engine.oracle.store.job["A"].schedule_halt is None
            await _wait(loop, lambda: engine.oracle.store.job["B"].status == "SUCCESS")
            return oracle_rows(engine.oracle)
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    monkeypatch.setattr(Engine, "perform_plan", clear_first)
    final = asyncio.run(run())
    [(seq, clear)] = [
        (seq, body)
        for seq, body in rows(root, "input")
        if body.get("kind") == "CLEAR_SCHEDULE_FAULT"
    ]
    attempt = clear["clear_terminal"]["attempt"]
    [done_at] = [
        finished
        for _, finished in rows(root, "follow_up")
        if finished["event"] == "done" and finished["attempt"] == attempt
    ]
    [outcome] = [item for _, item in rows(root, "outcome") if item["job"] == "A"]
    assert outcome["attempt"] == attempt and outcome["status"]["wrapper_outcome"] == "terminated"
    completions = [
        (offset, body)
        for offset, body in rows(root, "input")
        if body.get("kind") == "STATUS"
        and body["source"] == "adapter"
        and body["payload"]["job"] == "A"
    ]
    if stale:
        [(finished_seq, stale_input)] = completions
        [stale_result] = [
            body for _, body in rows(root, "decision") if body["index"] == stale_input["index"]
        ]
        assert stale_result["code"] == "stale_completion"
        assert done_at["seq"] == finished_seq > seq
    else:
        assert done_at["seq"] == seq
        assert not completions
    assert [(entry["job"], entry["ordinal"]) for _, entry in rows(root, "dispatch")] == [
        ("A", 1),
        ("B", 1),
    ]
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="clear with terminal step").oracle) == final


@pytest.mark.parametrize("cut", ["admitted", "dispatched", "observed"])
def test_a_halt_does_not_erase_an_accepted_start_or_repeat_a_wrapper(tmp_path, monkeypatch, cut):
    catalog = _estate(tmp_path, flow="outcome")
    root = tmp_path / "run"
    clock = Wall()
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}

    def stop_at_cut(self, *args, **kwargs):
        raise Cut(cut)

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
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule is not None)
            target = {"admitted": "spawn", "dispatched": "_launch", "observed": "commit_outcome"}[
                cut
            ]
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, target, stop_at_cut)
                clock.at = DUE
                _kick(engine, DUE, "a")
                with pytest.raises(Cut, match=cut):
                    await asyncio.wait_for(loop, 10)
        finally:
            await _close(engine, loop)

        earlier = [item for _, item in rows(root, "dispatch") if item["job"] == "A"]
        assert len(earlier) == int(cut != "admitted")
        effect = tmp_path / "A.effect"
        assert effect.exists() is (cut == "observed")
        assert not rows(root, "outcome")
        clock.at = NEXT
        engine = await resume_run(
            catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(catalog, start=NEXT),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            end = "FAILURE" if cut == "dispatched" else "SUCCESS"
            await _wait(loop, lambda: engine.oracle.store.job["A"].status == end)
            assert engine.oracle.store.job["A"].schedule_halt is not None
            assert not engine.journal.open.plans
            return earlier[0]["attempt"] if earlier else None
        finally:
            await _close(engine, loop)

    attempt = asyncio.run(run())
    [opened] = [item for _, item in rows(root, "dispatch") if item["job"] == "A"]
    [observed] = [item for _, item in rows(root, "outcome") if item["job"] == "A"]
    assert opened["ordinal"] == 1 and opened["attempt"] == observed["attempt"]
    if attempt is not None:
        assert opened["attempt"] == attempt
    if cut == "dispatched":
        assert observed["outcome"] == "unobservable" and not (tmp_path / "A.effect").exists()
    else:
        assert observed["outcome"] == "natural" and (tmp_path / "A.effect").read_text() == "A\n"


@pytest.mark.parametrize("release_during_recovery", [False, True])
def test_clear_releases_only_the_exact_previously_owed_replacement(
    tmp_path, monkeypatch, release_during_recovery
):
    work = tmp_path / "estate"
    write_config(work)
    text = work / "jobs.jil"

    def source(faulty):
        return (
            _source(tmp_path, flow="outcome", faulty=faulty)
            .replace("machine: localhost\n", "machine: localhost\nn_retrys: 1\n", 1)
            .replace("A.effect\n", 'A.effect; test "$DSL41_ATTEMPT" = 2\n', 1)
        )

    text.write_text(source(True))
    before = prepare_estate(work)
    root = tmp_path / "run"
    perform = Engine.perform_plan

    def park(self, attempt):
        if self._plans[attempt].job == "A":
            raise Cut("after retry plan")
        perform(self, attempt)

    async def run():
        clock = Wall()
        adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule is not None)
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "perform_plan", park)
                clock.at = DUE
                _kick(engine, DUE, "a")
                with pytest.raises(Cut, match="after retry plan"):
                    await asyncio.wait_for(loop, 10)
            [plan] = list(engine.journal.open.plans.values())
            assert plan.plan == "rerun"
            next_attempt = plan.steps[0]["attempt"]
        finally:
            await _close(engine, loop)

        clock.at = NEXT
        engine = await resume_run(
            before.catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(before.catalog, start=NEXT),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.recovery is None)
            halted = engine.oracle.store.job["A"]
            assert halted.schedule_halt.site.operation == "probe"
            assert plan.attempt in engine.journal.open.plans
            assert [r["ordinal"] for _, r in rows(root, "dispatch") if r["job"] == "A"] == [1]
            with monkeypatch.context() as scoped:
                scoped.setattr(JobTimer, "next", lambda self, at, **_: at + timedelta(days=1))
                refused = await engine.submit(
                    Event(at=clock.at, kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"}),
                    Envelope(request_id="still bad", expect={"job:A": halted.state_rev}),
                )
            assert refused.code == "schedule_fault_unresolved"
            assert engine.oracle.store.job["A"] == halted
            assert engine.journal.open.plans[plan.attempt].steps[0]["attempt"] == next_attempt
            text.write_text(source(False))
            after = prepare_estate(work)
            plan_update = reread(engine.update.live(), root / "plans", candidate=after)
            update = await engine.request_update(
                UpdateRequest(plan_update.token, 1, engine.baseline_id, "repair")
            )
            await update.applied
            a = engine.oracle.store.job["A"]
            assert a.schedule_halt is not None
            event = Event(at=clock.at, kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"})
            envelope = Envelope(request_id="release", expect={"job:A": a.state_rev})
            if release_during_recovery:
                engine.take_snapshot()
                await _close(engine, loop)
                engine = await resume_run(
                    after.catalog,
                    root,
                    clock=clock,
                    adapters=adapters,
                    scheduler=Scheduler(after.catalog, start=NEXT),
                    hold_open=True,
                )
                assert engine.oracle.store.job["A"] == a
                defer = Engine.defer
                offers, deferred = [], []

                def submit_on_owed(self, item, *, after):
                    defer(self, item, after=after)
                    if self is engine and item.plan == plan.attempt:
                        deferred.append(item)
                        assert self.recovery is not None and self._deferred.count(item) == 1
                        if not offers:
                            offers.append(engine.submit(event, envelope))

                with monkeypatch.context() as scoped:
                    scoped.setattr(Engine, "defer", submit_on_owed)
                    loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
                    await _wait(loop, lambda: bool(offers))
                    applied = await offers[0]
                assert len(deferred) == 2 and deferred[0] == deferred[1]
            else:
                applied = await engine.submit(event, envelope)
            assert applied.decision == "applied"
            await _wait(loop, lambda: engine.oracle.store.job["A"].status == "SUCCESS")
            assert plan.attempt not in engine.journal.open.plans
            assert not engine.oracle.store.job["A"].schedule_halt
            return next_attempt
        finally:
            await _close(engine, loop)

    attempt = asyncio.run(run())
    launches = [item for _, item in rows(root, "dispatch") if item["job"] == "A"]
    assert [r["ordinal"] for r in launches] == [1, 2]
    assert launches[1]["attempt"] == attempt
    assert (tmp_path / "A.effect").read_text().splitlines() == ["A", "A"]


@pytest.mark.parametrize("restore", [False, True])
def test_clearing_repaired_undated_member_does_not_repeat_the_edit_wake(tmp_path, restore):
    work = tmp_path / "estate"
    write_config(work)
    text = work / "jobs.jil"
    box = "insert_job: P\njob_type: b\n\n"
    dated = _source(tmp_path).replace(
        "insert_job: A\njob_type: c\n", "insert_job: A\njob_type: c\nbox_name: P\n", 1
    )
    text.write_text(box + dated)
    before = prepare_estate(work)
    root = tmp_path / "run"

    async def run():
        clock = Wall()
        adapters = {"CMD": LocalCommandAdapter(grace_seconds=1)}
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters=adapters,
            scheduler=Scheduler(before.catalog, start=OPEN),
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule is not None)
            engine.inject(Event(at=OPEN, kind="FORCE_STARTJOB", payload={"job": "P"}))
            engine.inject(
                Event(at=OPEN, kind="SET_GLOBAL", payload={"name": "ready", "value": "yes"})
            )
            clock.at = DUE
            _kick(engine, DUE, "fault")
            await _wait(loop, lambda: engine.oracle.store.job["A"].schedule_halt is not None)
            repaired = dated.replace(
                'condition: v(permit) = "yes"\ndate_conditions: 1\nrun_calendar: daily\nstart_times: "08:00"\n',
                'condition: v(ready) = "yes"\n',
            )
            text.write_text(box + repaired)
            candidate = prepare_estate(work)
            assert candidate.catalog.jobs["A"].schedule is None
            plan = reread(engine.update.live(), root / "plans", candidate=candidate)
            update = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "repair member")
            )
            await update.applied
            assert engine.oracle.store.job["A"].schedule_halt is not None
            assert engine.oracle.store.job["P"].status == "RUNNING"
            assert engine.oracle.store.job["A"].run_number == 0
            if restore:
                engine.take_snapshot()
                await _close(engine, loop)
                engine = await resume_run(
                    candidate.catalog,
                    root,
                    clock=clock,
                    adapters=adapters,
                    scheduler=Scheduler(candidate.catalog, start=DUE),
                    hold_open=True,
                )
                loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
                await _wait(loop, lambda: engine.recovery is None)

            a = engine.oracle.store.job["A"]
            assert a.schedule_halt is not None
            offered = Event(at=DUE, kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"})
            result = await engine.submit(
                offered, Envelope(request_id="clear member", expect={"job:A": a.state_rev})
            )
            assert result.decision == "applied"
            assert engine.oracle.store.job["A"].schedule is None
            assert engine.oracle.store.job["A"].run_number == 0
            assert engine.oracle.store.job["P"].run_number == 1
            assert not [r for _, r in rows(root, "dispatch") if r["job"] == "A"]

            engine.inject(
                Event(at=DUE, kind="SET_GLOBAL", payload={"name": "ready", "value": "yes"})
            )
            await _wait(loop, lambda: engine.oracle.store.job["A"].status == "SUCCESS")
            assert engine.oracle.store.job["P"].run_number == 1
        finally:
            await _close(engine, loop)

    asyncio.run(run())
    assert [r["ordinal"] for _, r in rows(root, "dispatch") if r["job"] == "A"] == [1]


@pytest.mark.parametrize(
    ("phase", "owner_run", "live", "protected"),
    [
        ("stopping", 1, True, True),
        ("complete", 1, True, True),
        ("hold", 1, True, True),
        ("rerun", 1, True, False),
        ("stopping", 2, True, False),
        ("stopping", 1, False, False),
    ],
)
def test_stop_projection_and_kill_share_logical_run_ownership(phase, owner_run, live, protected):
    catalog = lower_source("insert_job: A\njob_type: c\ncommand: A\n")
    oracle = Oracle(catalog)
    oracle.feed(Event(at=OPEN, kind="STARTJOB", payload={"job": "A"}))
    if not live:
        oracle.feed(Event(at=OPEN, kind="STATUS", payload={"job": "A", "status": "SUCCESS"}))
    ledger = OpenTable()
    if phase == "stopping":
        ledger.attempts["attempt"] = OpenAttempt(
            "attempt",
            "A",
            owner_run,
            1,
            None,
            1,
            OPEN.isoformat(),
            stop="update_stop",
            protects_stop=True,
        )
    else:
        ledger.plans["attempt"] = OpenPlan(
            1, "attempt", "A", owner_run, phase, [], stop_cause="update_stop"
        )
    facts = ledger.protected_runs()
    with oracle.batch(OPEN, stop_protection=facts):
        pass
    current = oracle.store.job["A"]
    assert current.stop_waiting == protected
    decision = apply_attempt(
        oracle,
        Attempt(
            index=2,
            at=OPEN,
            request_id="kill",
            fingerprint="kill",
            kind="KILLJOB",
            payload={"job": "A"},
            source="control",
            expect={"job:A": current.state_rev},
            protected_runs=facts,
        ),
    ).result
    assert decision.decision == "applied"
    assert (decision.stop_noop is not None) == protected
    if protected:
        assert oracle.store.job["A"] == current and not decision.revisions
        changed = apply_attempt(
            oracle,
            Attempt(
                index=3,
                at=OPEN,
                request_id="status",
                fingerprint="status",
                kind="STATUS",
                payload={"job": "A", "status": "FAILURE"},
                source="control",
                expect={"job:A": current.state_rev},
                protected_runs=facts,
            ),
        ).result
        ended = oracle.store.job["A"]
        assert ended.status == "FAILURE" and not ended.stop_waiting
        assert changed.revisions == {"job:A": current.state_rev + 1}
    else:
        assert oracle.store.job["A"].status == ("TERMINATED" if live else "SUCCESS")


@pytest.mark.parametrize("authority", ["update_stop", "oracle_kill"])
def test_kill_revision_tracks_first_stop_and_owed_replacement(short_root, monkeypatch, authority):
    work = short_root / "estate"
    write_config(work)
    path = work / "jobs.jil"
    ready, release = short_root / "ready", short_root / "release"
    command_line = (
        f"trap '' TERM; touch {shlex.quote(str(ready))}; "
        f"while [ ! -f {shlex.quote(str(release))} ]; do /bin/sleep .01; done"
    )
    j = "insert_job: A\njob_type: c\ncommand: {}\nmachine: localhost\n"
    path.write_text(j.format("exec /bin/sh -c " + shlex.quote(command_line)))
    before = prepare_estate(work)
    root = short_root / "run"
    perform = Engine.perform_plan
    owed = []

    def postpone(self, attempt):
        plan = self.journal.open.plans.get(attempt)
        if plan is not None and plan.job == "A" and plan.plan == "rerun":
            owed.append(attempt)
        else:
            perform(self, attempt)

    async def run():
        clock = Wall()
        engine = start_run(
            before.catalog,
            root,
            clock=clock,
            adapters={"CMD": LocalCommandAdapter(grace_seconds=8)},
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            hold_open=True,
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))

        async def status():
            return (await client.request({"cmd": "status", "job": "A"}))["jobs"]["A"]

        def kill(view, name, signals=(2, 9)):
            return command(
                "KILLJOB",
                {"job": "A", "kill_signals": list(signals)},
                key="job:A",
                revision=view["state_rev"],
                baseline_id=engine.baseline_id,
                request_id=name,
            )

        try:
            engine.inject(Event(at=OPEN, kind="FORCE_STARTJOB", payload={"job": "A"}))
            await _wait(
                loop, lambda: ready.exists() and engine.attempt_view("A")["state"] == "RUNNING"
            )
            running = await status()
            assert running["status"] == running["attempt"]["state"] == "RUNNING"
            engine.take_snapshot()
            _assert_stop_cut(root, running["state_rev"], waiting=False, check_owner=False)
            if authority == "oracle_kill":
                first_kill = await client.request(kill(running, "first", signals=(15, 9)))
                assert first_kill["ok"], first_kill
                first = await status()
                assert first["state_rev"] == running["state_rev"] + 1
                assert first["status"] == "TERMINATED"
                assert first["attempt"]["cause"] == "oracle_kill"
            path.write_text(j.format("true"))
            plan = reread(engine.update.live(), root / "plans", candidate=prepare_estate(work))
            update = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "change")
            )
            stopping = await status()
            assert stopping["attempt"]["state"] == "STOPPING"
            assert stopping["attempt"]["cause"] == authority
            if authority == "oracle_kill":
                assert stopping == first
                release.touch()
                applied = await asyncio.wait_for(update.applied, 10)
                assert applied["stopped"] == [["A", "none"]]
                return stopping["attempt"]["run_id"], oracle_rows(engine.oracle), None
            assert stopping["status"] == "RUNNING" and stopping["run_number"] == 1
            stale_live = await client.request(kill(running, "stale-live"))
            fresh = kill(stopping, "fresh-live")
            done = await client.request(fresh)
            assert done["ok"] and not done["revisions"]
            assert done["stop_noop"]["revision"] == stopping["state_rev"]
            assert done["stop_noop"]["reason"] == "first_stop_pending"
            assert done["stop_noop"]["owner"]["attempt"] == stopping["attempt"]["run_id"]
            assert done["stop_noop"]["owner"]["stop_cause"] == authority
            assert (await client.request(fresh))["index"] == done["index"]
            assert (await status())["attempt"] == stopping["attempt"]
            assert (await status())["state_rev"] == stopping["state_rev"]
            assert not list(root.rglob("status.json"))
            engine.take_snapshot()
            _assert_stop_cut(root, stopping["state_rev"], waiting=True)

            release.touch()
            applied = await asyncio.wait_for(update.applied, 10)
            assert applied["stopped"] == [["A", "rerun"]]
            [attempt] = owed
            assert attempt == stopping["attempt"]["run_id"]
            ended = await status()
            assert "attempt" not in ended and ended["status"] == "RUNNING"
            assert ended["run_number"] == 1
            assert (running["state_rev"], stopping["state_rev"], ended["state_rev"]) == (
                running["state_rev"],
                running["state_rev"] + 1,
                running["state_rev"] + 2,
            )
            assert stale_live["code"] == "precondition_failed"
            engine.take_snapshot()
            _assert_stop_cut(root, ended["state_rev"], waiting=False)
            retried = await client.request(fresh)
            assert retried["index"] == done["index"] and retried["stop_noop"] == done["stop_noop"]
            assert (await client.request(kill(stopping, "stale-ended")))["code"] == (
                "precondition_failed"
            )
            assert attempt in engine.journal.open.plans
            assert (await client.request(kill(ended, "fresh-ended")))["ok"]
            assert attempt not in engine.journal.open.plans
            assert (await status())["status"] == "TERMINATED"
            engine.take_snapshot()
            return attempt, oracle_rows(engine.oracle), (fresh, done)
        finally:
            release.touch(exist_ok=True)
            await client.close()
            await server.close()
            await _close(engine, loop)

    monkeypatch.setattr(Engine, "perform_plan", postpone)
    original, final, retry = asyncio.run(run())
    [outcome] = [item for _, item in rows(root, "outcome") if item["job"] == "A"]
    assert outcome["attempt"] == original and outcome["cause"] == authority
    assert [r["ordinal"] for _, r in rows(root, "dispatch") if r["job"] == "A"] == [1]
    if authority == "oracle_kill":
        [first_stop] = [
            item for _, item in rows(root, "engine") if item["event"] == "attempt_stop_accepted"
        ]
        assert first_stop["cause"] == authority and first_stop["attempt"] == original
        return
    assert (
        len(
            [
                item
                for _, item in rows(root, "follow_up")
                if item["event"] == "done" and item["attempt"] == original
            ]
        )
        == 1
    )
    assert not [
        item for _, item in rows(root, "engine") if item["event"] == "attempt_stop_accepted"
    ]
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="stop eligibility").oracle) == final

    async def restart():
        candidate = prepare_estate(work)
        engine = await resume_run(
            candidate.catalog,
            root,
            clock=Wall(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=8)},
            hold_open=True,
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _wait(loop, lambda: engine.recovery is None)
            request, first = retry
            ended = await client.request(request)
            assert ended["index"] == first["index"] and ended["stop_noop"] == first["stop_noop"]
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    asyncio.run(restart())
    assert [r["ordinal"] for _, r in rows(root, "dispatch") if r["job"] == "A"] == [1]


def _assert_stop_cut(root, revision, *, waiting, check_owner=True):
    with closing(open_reader(root)) as store:
        snap = read_snapshot(store, where="stop boundary")
        rebuilt = replay_store(store, where="stop boundary")
        replayed = rebuilt.oracle.store.job["A"]
        assert snap.rows.jobs["A"] == replayed
        assert replayed.state_rev == revision and replayed.stop_waiting is waiting
        if not check_owner:
            return
        raw = decode(store.latest_snapshot().data)
        raw["oracle"]["jobs"]["A"]["stop_waiting"] = not waiting
        with pytest.raises(StoredStateRefused, match="stop eligibility disagrees with ledger"):
            decode_snapshot(snap.seq, canonical_bytes(raw), where="corrupt stop projection")

        raw = decode(store.latest_snapshot().data)
        [owner] = raw["open"]["attempts" if waiting else "plans"]
        owner["stop" if waiting else "stop_cause"] = "oracle_kill"
        with pytest.raises(StoredStateRefused, match="first stop owner hash disagrees"):
            decode_snapshot(snap.seq, canonical_bytes(raw), where="corrupt snapshot stop cause")

        records = [record for _, record in store.read_from(0)]
        if waiting:
            at = next(
                index
                for index, record in enumerate(records)
                if record.kind == "input" and record.payload.get("request_id") == "fresh-live"
            )
            missing = {k: v for k, v in records[at].payload.items() if k != "protected_runs"}
            pattern = "input omits an accepted first stop or terminal ordering owner"
            journal = read_journal(store)
            [decision] = [r for r in journal if r.get("stop_noop") is not None]
            decision.pop("stop_noop")
            with pytest.raises(StatechartError, match="first stop disposition"):
                replay_inputs(Oracle(rebuilt.oracle.catalog), journal)
            with closing(MemoryStore()) as corrupt:
                for item in records:
                    if (receipt := item.payload.get("stop_noop")) is not None:
                        owner = {**receipt["owner"], "stop_cause": None}
                        item = replace(
                            item,
                            payload={
                                **item.payload,
                                "stop_noop": {**receipt, "owner": owner},
                            },
                        )
                    corrupt.append(item)
                with pytest.raises(
                    StoredStateRefused, match="no-op requires .* accepted first stop"
                ):
                    read_tail(corrupt, 0, where="invalid no-op cause")
        else:
            at = next(
                index
                for index, record in enumerate(records)
                if record.kind == "follow_up" and record.payload.get("stop_cause")
            )
            with closing(MemoryStore()) as duplicate:
                duplicate.append(*records, records[at])
                with pytest.raises(StoredStateRefused, match="follow-up plan is already committed"):
                    read_tail(duplicate, 0, where="duplicate plan")
            missing = {k: v for k, v in records[at].payload.items() if k != "stop_cause"}
            pattern = "follow-up first stop disagrees with its attempt"
        records[at] = replace(records[at], payload=missing)
        with closing(MemoryStore()) as corrupt:
            corrupt.append(*records)
            with pytest.raises(StoredStateRefused, match=pattern):
                read_tail(corrupt, 0, where="missing stop evidence")


def test_quarantined_terminal_hold_pays_its_stop_owner_in_one_revision(short_root, monkeypatch):
    work = short_root / "estate"
    write_config(work)
    (work / "non-idempotent.toml").write_text('[jobs]\nA = "has effect"\n')
    ready, release = short_root / "ready", short_root / "release"
    command_line = (
        f"trap '' TERM; touch {shlex.quote(str(ready))}; "
        f"while [ ! -f {shlex.quote(str(release))} ]; do /bin/sleep .01; done"
    )
    definition = "insert_job: A\njob_type: c\ncommand: {}\nmachine: localhost\n"
    source = work / "jobs.jil"
    source.write_text(definition.format("exec /bin/sh -c " + shlex.quote(command_line)))
    before = prepare_estate(work)
    root = short_root / "run"
    adapters = {"CMD": LocalCommandAdapter(grace_seconds=8)}
    perform_plan = Engine.perform_plan

    def use_small_item_budget(self, attempt):
        plan = self.journal.open.plans.get(attempt)
        if plan is not None and plan.plan == "hold":
            assert plan.stop_cause == "update_stop"
            self.oracle._cap = 1
        perform_plan(self, attempt)

    async def run():
        engine = start_run(
            before.catalog,
            root,
            clock=Wall(),
            adapters=adapters,
            hold_open=True,
            launched=main_config.profile_of(before),
            source_capture=main_config.encoded_parts(before),
            non_idempotent={"A": "has effect"},
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=OPEN, kind="STARTJOB", payload={"job": "A"}))
            await _wait(loop, ready.exists)
            source.write_text(definition.format("true"))
            after = prepare_estate(work)
            plan = reread(engine.update.live(), root / "plans", candidate=after)
            update = await engine.request_update(
                UpdateRequest(plan.token, 1, engine.baseline_id, "change")
            )
            prior = engine.oracle.store.job["A"]
            assert prior.status == "RUNNING" and prior.stop_waiting and prior.state_rev == 2
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "perform_plan", use_small_item_budget)
                release.touch()
                await _wait(loop, lambda: bool(engine.quarantined))
            [quarantine] = [decision for decision, _ in engine.quarantined]
            assert quarantine.code == "engine_apply_faulted"
            assert quarantine.revisions == {"job:A": 3}
            assert (await update.applied)["stopped"] == [["A", "hold"]]
            final = engine.oracle.store.job["A"]
            assert final.status == "RUNNING" and final.state_rev == 3
            assert not final.stop_waiting and not final.on_hold and not engine.journal.open.plans
        finally:
            release.touch(exist_ok=True)
            await _close(engine, loop)

        engine = await resume_run(
            after.catalog, root, clock=Wall(), adapters=adapters, hold_open=True
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        client = ControlClient(server.path)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            exposed = (await client.request({"cmd": "status", "job": "A"}))["jobs"]["A"]
            assert exposed["state_rev"] == final.state_rev and "attempt" not in exposed
            for revision, request_id in ((prior.state_rev, "stale"), (final.state_rev, "fresh")):
                answer = await client.request(
                    command(
                        "KILLJOB",
                        {"job": "A"},
                        key="job:A",
                        revision=revision,
                        baseline_id=engine.baseline_id,
                        request_id=request_id,
                    )
                )
                if request_id == "stale":
                    assert answer["code"] == "precondition_failed"
                else:
                    assert answer["ok"] and answer["revisions"] == {"job:A": 4}
            assert engine.oracle.store.job["A"].status == "TERMINATED"
        finally:
            await client.close()
            await server.close()
            await _close(engine, loop)

    asyncio.run(run())
    records = [record for _, record in read_records(root)]
    [outcome] = [r.payload for r in records if r.kind == "outcome"]
    [plan] = [r.payload for r in records if r.kind == "follow_up" and r.payload["event"] == "plan"]
    [paid] = [r for r in records if r.kind == "follow_up" and r.payload["event"] == "done"]
    assert plan["stop_cause"] == outcome["cause"] == "update_stop"
    assert paid.payload["attempt"] == outcome["attempt"] == plan["attempt"]
    assert [r.payload["ordinal"] for r in records if r.kind == "dispatch"] == [1]
    cases = [
        (lambda r: None if r is paid else r, "omitted terminal payment"),
        (
            lambda r: replace(
                r, payload={k: v for k, v in r.payload.items() if k != "terminal_step"}
            ),
            "terminal done mark lacks its authorized input receipt",
        ),
        (
            lambda r: (
                replace(r, payload={**r.payload, "kind": "KILLJOB"})
                if "terminal_step" in r.payload
                else r
            ),
            "terminal step names a different completion input",
        ),
        (
            lambda r: (
                replace(
                    r,
                    payload={
                        **r.payload,
                        "terminal_step": {**r.payload["terminal_step"], "seq": 1},
                    },
                )
                if "terminal_step" in r.payload
                else r
            ),
            "terminal payment disagrees with its exact open plan",
        ),
    ]
    for corrupt, pattern in cases:
        with closing(MemoryStore()) as copy:
            copy.append(*(changed for r in records if (changed := corrupt(r)) is not None))
            with pytest.raises(StoredStateRefused, match=pattern):
                read_tail(copy, 0, where="terminal payment")

    with closing(MemoryStore()) as truncated:
        truncated.append(*records[: records.index(paid)])
        for read in (read_tail, read_offline):
            with pytest.raises(StoredStateRefused, match="omitted terminal payment"):
                read(truncated, 0, where="truncated terminal payment")

    [plan_seq] = [
        seq
        for seq, record in read_records(root)
        if record.kind == "follow_up" and record.payload["event"] == "plan"
    ]
    assert delete_journal_rows(root, lambda seq, _kind, _body: seq >= plan_seq)

    async def refuse_incomplete_outcome():
        after = prepare_estate(work)
        with pytest.raises(StoredStateRefused, match="stop eligibility disagrees with ledger"):
            await resume_run(after.catalog, root, clock=Wall(), adapters=adapters)

    asyncio.run(refuse_incomplete_outcome())
