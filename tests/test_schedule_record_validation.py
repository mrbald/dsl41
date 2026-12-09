"""Broken schedule facts refuse at the store and replay boundaries."""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_job_schedule_edits import close, definition, start, update
from test_job_schedule_faults import B_DUE, DUE, OPEN, _source
from test_update_wiring import Estate

from dsl41.canon import canonical_bytes, decode
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleResume
from dsl41.job_timer import CalendarEvaluationRefused, JobTimer
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import Attempt, Envelope
from dsl41.runner_clock import VirtualClock
from dsl41.runner_config import oracle_reading
from dsl41.runner_journal import (
    ReplayFault,
    StoredStateRefused,
    decode_snapshot,
    encode_snapshot,
    input_record,
    load_configuration,
    open_reader,
    oracle_rows,
    read_attempts,
    read_journal,
    read_records,
    replay_inputs,
    wire_record,
)
from dsl41.runner_startup import resume_run, start_run
from dsl41.state_machine import StatechartError


def _setup(home):
    text = _source(home)
    estate = Estate(home, text)
    return start(home, estate, at=OPEN), estate, text


def _initial_oracle(store):
    cfg = load_configuration(store, 1, where="record validation")
    return Oracle(cfg.catalog, **oracle_reading(cfg.profile))


def _clear(engine, at, request_id):
    return engine.submit(
        Event(at=at, kind="CLEAR_SCHEDULE_FAULT", payload={"job": "A"}),
        Envelope(request_id=request_id, expect={"job:A": engine.oracle.store.job["A"].state_rev}),
    )


@pytest.fixture
def native_fault(tmp_path):
    async def scenario():
        engine, _, _ = _setup(tmp_path)
        try:
            await engine.run_until_quiescent(DUE)
            row = engine.oracle.store.job["A"]
            assert row.status == "INACTIVE" and row.schedule_halt is not None
            snapshot = encode_snapshot(
                engine.oracle,
                frontiers=engine.frontiers,
                position=engine.journal.position,
                config_rev=engine.config_rev,
                open_table=engine.journal.open,
            )
            return engine.run_root, snapshot, oracle_rows(engine.oracle)
        finally:
            await close(engine)

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "operation, through_delta, message",
    [
        ("busy", None, "settlement requires an interval"),
        ("swap", -1, "settlement ends before its boundary"),
        ("probe", None, "probe requires its observation instant"),
    ],
)
def test_stored_fault_refuses_an_invalid_operation(native_fault, operation, through_delta, message):
    root, _, _ = native_fault
    wires = read_journal(root)
    [decision] = [wire for wire in wires if wire.get("schedule_faults")]
    [fault] = decision["schedule_faults"]
    site = fault["site"]
    site["operation"] = operation
    if through_delta is not None:
        site["through"] = (DUE + timedelta(minutes=through_delta)).isoformat()
    with closing(open_reader(root)) as store, pytest.raises(ValidationError, match=message):
        replay_inputs(_initial_oracle(store), wires)


@pytest.mark.parametrize("corruption", ["missing", "misordered", "replaced_token"])
def test_replay_requires_the_ordered_receipt_for_the_actual_calendar_refusal(
    native_fault, corruption
):
    root, _, live = native_fault
    raw = read_journal(root)
    [healthy] = [r for r in raw if r["rec"] == "decision" and not r.get("schedule_faults")]
    assert healthy["decision"] == "applied"
    with closing(open_reader(root)) as store:
        oracle = _initial_oracle(store)
        replay_inputs(oracle, raw)
        assert oracle_rows(oracle) == live
        damaged = deepcopy(raw)
        [decision] = [wire for wire in damaged if wire.get("schedule_faults")]
        [fault] = decision["schedule_faults"]
        if corruption == "missing":
            del decision["schedule_faults"], decision["schedule_halts"]
            message = "schedule refusal has no receipt"
        elif corruption == "misordered":
            fault["position"] += 1
            message = "schedule refusal has no receipt"
        else:
            fault["site"]["occurrence"]["token"] += 1
            message = "schedule fault receipt does not match"
        with pytest.raises(StatechartError, match=message) as failed:
            replay_inputs(_initial_oracle(store), damaged)
        if corruption != "replaced_token":
            assert isinstance(failed.value.__cause__, CalendarEvaluationRefused)


@pytest.mark.parametrize("corruption", ["moved_boundary", "pending_while_halted"])
def test_snapshot_rejects_inconsistent_halt_and_pending_facts(native_fault, corruption):
    _, original, _ = native_fault
    valid = decode_snapshot(1, original, where="genuine halted job")
    schedule = valid.rows.jobs["A"].schedule
    assert schedule is not None and schedule.halt is not None and schedule.pending is None
    raw = decode(original)
    saved = raw["oracle"]["jobs"]["A"]["schedule"]
    if corruption == "moved_boundary":
        saved["boundary"] = (schedule.boundary + timedelta(seconds=1)).isoformat()
        message = "schedule halt disagrees with its settled boundary"
    else:
        saved["pending"] = {"due": (schedule.boundary + timedelta(hours=1)).isoformat(), "token": 1}
        message = "pending occurrence disagrees with its schedule boundary or halt"
    with pytest.raises(StoredStateRefused, match=message):
        decode_snapshot(1, canonical_bytes(raw), where="corrupt halted job")


@pytest.mark.parametrize(
    "action, changes, message",
    [
        ("tick", {"source": "control"}, "scheduled work requires a trusted engine input"),
        ("tick", {"payload": {"job": "B"}}, "tick and STARTJOB payload disagree"),
        ("tick", {"at": OPEN.isoformat()}, "tick cannot be admitted before its due instant"),
        ("resume", {"kind": "STARTJOB", "rec": "input"}, "RESUME carries no client verb"),
        ("resume", {"at": DUE.isoformat()}, "RESUME stamp must lie between"),
    ],
)
def test_decoded_scheduler_input_requires_authentic_origin_target_and_time(
    native_fault, action, changes, message
):
    root, _, _ = native_fault
    wires = read_journal(root)
    [wire] = [row for row in wires if row.get("schedule", {}).get("action") == action]
    assert len(read_attempts([wire])) == 1
    with pytest.raises(ValidationError, match=message):
        read_attempts([wire | changes])
    assert read_journal(root) == wires


@pytest.mark.parametrize("empty", [True, False], ids=["no-recurrence", "future-slot"])
def test_release_receipt_decodes_real_empty_or_future_slot_and_refuses_bad_bounds(
    tmp_path, empty, capsys
):
    old = 'date_conditions: 1\nrun_calendar: daily\nstart_times: "08:00"\n'
    new = "" if empty else 'date_conditions: 1\ndays_of_week: all\nstart_times: "18:00"\n'

    async def scenario():
        engine, estate, text = _setup(tmp_path)
        try:
            await engine.run_until_quiescent(DUE)
            fault = engine.oracle.store.job["A"].schedule_halt
            assert fault is not None and old in text
            at = DUE + timedelta(seconds=20)
            await update(engine, estate, text.replace(old, new), at=at)
            assert engine.oracle.store.job["A"].schedule_halt == fault
            capsys.readouterr()
            result = _clear(engine, at, "explicit-clear")
            await engine.run_until_quiescent(at)
            release = (await result).schedule_release
            assert release is not None and release.fault == fault and release.boundary == at
            assert release.due == (None if empty else DUE.replace(hour=18))
            assert engine.oracle.store.job["A"].run_number == 0
            before = oracle_rows(engine.oracle)
            second = _clear(engine, at, "clear-healthy-job")
            await engine.run_until_quiescent(at)
            rejection = await second
            assert rejection.code == "schedule_not_halted" and rejection.schedule_release is None
            assert oracle_rows(engine.oracle) == before
            await engine.run_until_quiescent(B_DUE)
            assert engine.oracle.store.job["B"].status == "SUCCESS"
            wires = read_journal(engine.run_root)
            assert capsys.readouterr().err == ""
            with closing(open_reader(engine.run_root)) as store:

                def read_config(rev):
                    return load_configuration(store, rev, where="release validation")

                replay = _initial_oracle(store)
                replay_inputs(replay, wires, configs=read_config)
                assert oracle_rows(replay) == oracle_rows(engine.oracle)
                for key, value, message in (
                    (
                        "boundary",
                        fault.site.boundary - timedelta(microseconds=1),
                        "schedule release precedes the fault boundary",
                    ),
                    ("due", at, "schedule release must name a strictly future slot"),
                ):
                    bad = deepcopy(wires)
                    [receipt] = [
                        row["schedule_release"] for row in bad if "schedule_release" in row
                    ]
                    receipt[key] = value.isoformat()
                    with pytest.raises(ValidationError, match=message):
                        replay_inputs(_initial_oracle(store), bad, configs=read_config)

                [clear] = [
                    row
                    for row in wires
                    if row.get("request_id") == "explicit-clear" and row["rec"] == "input"
                ]
                [(seq, plan)] = [
                    (seq, record.payload)
                    for seq, record in read_records(engine.run_root)
                    if record.kind == "follow_up" and record.payload.get("event") == "plan"
                ]
                owed = {
                    "attempt": plan["attempt"],
                    "seq": seq,
                    "payload": plan["steps"][0]["payload"],
                }
                assert owed["payload"]["job"] == "B"
                for change, message in (
                    (
                        {"expect": {"job:B": clear["expect"]["job:A"]}},
                        "schedule clear requires the intended job revision",
                    ),
                    ({"clear_terminal": owed}, "clear terminal work names the wrong input or job"),
                ):
                    with pytest.raises(ValidationError, match=message):
                        read_attempts([clear | change])

                for corruption, message in (
                    ("rejected", "schedule release receipt names the wrong decision"),
                    ("missing", "applied clear has no release receipt"),
                    ("later_boundary", "release does not match the outstanding schedule fault"),
                ):
                    bad = deepcopy(wires)
                    [decision] = [row for row in bad if "schedule_release" in row]
                    if corruption == "rejected":
                        decision.update(
                            decision=rejection.decision,
                            code=rejection.code,
                            reason=rejection.reason,
                        )
                    elif corruption == "missing":
                        del decision["schedule_release"]
                    else:
                        decision["schedule_release"]["boundary"] = (
                            at + timedelta(microseconds=1)
                        ).isoformat()
                    refused = _initial_oracle(store)
                    with pytest.raises(StatechartError, match=message):
                        replay_inputs(refused, bad, configs=read_config)
                    row = refused.store.job["A"]
                    assert row.schedule_halt == fault and row.schedule.pending is None
                    assert row.run_number == 0
            assert read_journal(engine.run_root) == wires
            assert capsys.readouterr().err == ""
        finally:
            await close(engine)

    asyncio.run(scenario())


@pytest.mark.parametrize("fault_cls", [StatechartError, RuntimeError])
def test_failed_release_qualification_leaves_the_original_halt(
    tmp_path, monkeypatch, capsys, fault_cls
):
    async def scenario():
        engine, estate, text = _setup(tmp_path)
        try:
            await engine.run_until_quiescent(DUE)
            at = DUE + timedelta(seconds=20)
            await update(
                engine, estate, text.replace('start_times: "08:00"', 'start_times: "18:00"'), at=at
            )
            assert engine.oracle.store.job["A"].schedule_halt is not None
            before = engine.frontiers, oracle_rows(engine.oracle), read_journal(engine.run_root)
            capsys.readouterr()
            original = fault_cls("release qualification failed")

            def failed_next(self, *args, **kwargs):
                raise original

            clear = _clear(engine, at, "failed-qualification")
            try:
                with monkeypatch.context() as scoped:
                    scoped.setattr(JobTimer, "next", failed_next)
                    with pytest.raises(fault_cls) as failed:
                        await engine.run_until_quiescent(at)
                assert failed.value is original is engine.failure.cause
                assert (
                    engine.frontiers,
                    oracle_rows(engine.oracle),
                    read_journal(engine.run_root),
                ) == before
                assert capsys.readouterr().err == ""
            finally:
                clear.cancel()
        finally:
            await close(engine)

    asyncio.run(scenario())


def test_replay_refuses_a_changed_downtime_settlement(tmp_path, capsys):
    async def scenario():
        catalog = lower_source(definition(when="08:00"))
        adapters = {"CMD": FakeAdapter()}
        root = tmp_path / "run"
        engine = start_run(
            catalog, root, clock=VirtualClock(OPEN), adapters=adapters, enable_schedules=True
        )
        try:
            await engine.run_until_quiescent(OPEN)
        finally:
            await close(engine)
        restart = DUE + timedelta(minutes=5)
        resumed = await resume_run(
            catalog, root, clock=VirtualClock(restart), adapters=adapters, enable_schedules=True
        )
        try:
            await resumed.run_until_quiescent(restart)
            wires = read_journal(root)
            assert not any(row["rec"] == "dispatch" for row in wires)
            capsys.readouterr()
            with closing(open_reader(root)) as store:
                replay = _initial_oracle(store)
                replay_inputs(replay, wires)
                assert oracle_rows(replay) == oracle_rows(resumed.oracle)
                damaged = deepcopy(wires)
                [receipt] = [
                    item for row in damaged for item in row.get("schedule_settlements", [])
                ]
                assert receipt["job"] == "x" and receipt["count"] == 1
                receipt["count"] += 1
                with pytest.raises(ReplayFault, match="schedule settlement changed"):
                    replay_inputs(_initial_oracle(store), damaged)
            assert read_journal(root) == wires
            assert capsys.readouterr().err == ""
        finally:
            await close(resumed)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "corruption, message",
    [
        ("admission_bound", "admission floor lies outside"),
        ("genesis", "genesis RESUME floor must equal"),
        ("unbound_probe", "probes require an accepted configuration"),
        ("duplicate_probe", "names two probes for one job"),
        ("late_probe", "probe is later than the RESUME floor"),
    ],
)
def test_resume_wire_refuses_invalid_floors_and_probe_notes(corruption, message):
    resume = ScheduleResume(opening=OPEN, admission_floor=OPEN, floor=DUE)
    attempt = Attempt(
        at=OPEN,
        index=1,
        request_id="engine:1",
        fingerprint="resume",
        source="scheduler",
        schedule=resume,
    )
    wire = wire_record(input_record(attempt))
    assert wire is not None and read_attempts([wire]) == [attempt]
    raw = wire["schedule"]
    if corruption == "admission_bound":
        raw["admission_floor"] = (DUE + timedelta(seconds=1)).isoformat()
    elif corruption == "genesis":
        raw["genesis"] = True
    else:
        probe_at = DUE + timedelta(seconds=1) if corruption == "late_probe" else DUE
        probe = {"job": "A", "at": probe_at.isoformat(), "cause": "accepted rule refused"}
        raw["probes"] = [probe, probe.copy()] if corruption == "duplicate_probe" else [probe]
        if corruption != "unbound_probe":
            raw["configuration"] = 1
    with pytest.raises(ValidationError, match=message):
        read_attempts([wire])


def test_calendar_invariant_propagates_unchanged_before_admission(tmp_path, monkeypatch):
    async def scenario():
        engine, _, _ = _setup(tmp_path)
        fault = StatechartError("injected recurrence invariant")
        before = read_journal(engine.run_root)

        def failed_next(self, *args, **kwargs):
            raise fault

        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(JobTimer, "next", failed_next)
                with pytest.raises(StatechartError) as raised:
                    await engine.run_until_quiescent(OPEN)
            assert raised.value is fault is engine.failure.cause
            assert read_journal(engine.run_root) == before
        finally:
            await close(engine)

    asyncio.run(scenario())
