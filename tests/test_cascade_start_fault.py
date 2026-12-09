"""Job decision faults preserve the input that caused the cascade (DL-598)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_job_schedule_faults import OPEN

from dsl41 import job_chart
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleOperation
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import Envelope, apply_attempt
from dsl41.runner_clock import VirtualClock
from dsl41.runner_control import ControlServer
from dsl41.runner_journal import (
    decode_snapshot,
    encode_snapshot,
    oracle_rows,
    read_attempts,
    read_journal,
    replay_inputs,
)
from dsl41.runner_startup import resume_run, start_run
from dsl41.state_machine import StatechartError


@pytest.mark.parametrize("trigger", ["control", "control-verdict", "completion", "box"])
def test_fault_belongs_to_undated_job_across_inputs_restart_and_clear(
    tmp_path, monkeypatch, trigger
):
    root = tmp_path / "run"
    member = "box_name: bx\n" if trigger == "box" else ""
    gate = "s(parent)" if trigger == "completion" else "v(go) = yes"
    jobs = ("ref", "sibling") if trigger.startswith("control") else ("ref",)
    text = "insert_job: bx\njob_type: b\n"
    text += "insert_job: parent\njob_type: c\ncommand: true\nmachine: m\n"
    for name in jobs:
        text += f"insert_job: {name}\njob_type: c\n{member}command: true\nmachine: m\ncondition: {gate}\n"
    catalog = lower_source(text)
    state = "broken"
    attempts = []
    original = Oracle._cond_true

    def fail(oracle, job):
        attempts.append(job)
        if state == "replay":
            pytest.fail("replay evaluated a decision with a receipt")
        if state == "broken":
            oracle.store.set_global("tentative", "discard")
            raise KeyError(f"decision of {job}")

    def evaluate(self, condition, evaluator):
        if evaluator in jobs and (
            trigger != "completion" or self.store.job["parent"].status == "SUCCESS"
        ):
            fail(self, evaluator)
        return original(self, condition, evaluator)

    verdict = job_chart.start_verdict

    def checked_verdict(ctx):
        facts = ctx.event.payload
        if facts.cause == "SET_GLOBAL go" and facts.source is None and not ctx.ancestry:
            fail(facts._oracle, facts._job)
        return verdict(ctx)

    if trigger == "control-verdict":
        monkeypatch.setattr(job_chart, "start_verdict", checked_verdict)
    else:
        monkeypatch.setattr(Oracle, "_cond_true", evaluate)
    adapters = {"CMD": FakeAdapter()}
    clock = VirtualClock(OPEN)

    def event(kind, **payload):
        return Event(at=clock.now(), kind=kind, payload=payload)

    async def run():
        nonlocal state
        engine = start_run(catalog, root, clock=clock, adapters=adapters)
        try:
            if trigger.startswith("control"):
                engine.inject(event("SET_GLOBAL", name="go", value="yes"))
            else:
                engine.inject(event("STARTJOB", job="bx" if trigger == "box" else "parent"))
            await engine.run_until_quiescent(OPEN)
            assert not engine.refused_inputs and not engine.quarantined
            if trigger.startswith("control"):
                assert engine.oracle.store.global_value("go") == "yes"
            elif trigger == "completion":
                assert engine.oracle.store.job["parent"].status == "SUCCESS"
            else:
                assert engine.oracle.store.job["bx"].status == "RUNNING"
            target = engine.oracle.store.job["ref"]
            fault = target.schedule_halt
            assert fault.site.operation == "decision" and fault.site.start_phase == (
                "verdict" if trigger == "control-verdict" else "condition"
            )
            assert fault.site.occurrence is None and fault.site.decision_index > 0
            assert all(engine.oracle.store.job[name].schedule_halt for name in jobs)
            assert engine.oracle.store.global_value("tentative") is None
            assert target.run_number == 0
            saved = encode_snapshot(
                engine.oracle,
                frontiers=engine.frontiers,
                position=engine.journal.position,
                config_rev=engine.config_rev,
                open_table=engine.journal.open,
            )
            snapshot = decode_snapshot(
                engine.journal.store.last_seq(), saved, where="undated start halt"
            )
            assert snapshot.rows.schedule_floor is None and snapshot.rows.jobs["ref"] == target
            log = read_journal(root)
            before = oracle_rows(engine.oracle)
        finally:
            await engine.shutdown()
            engine.journal.close()
        state = "replay"
        replayed = Oracle(catalog)
        replay_inputs(replayed, log)
        assert oracle_rows(replayed) == before
        [record] = [row for row in log if row.get("schedule_faults")]
        assert record["decision"] == "applied"
        receipts = record["schedule_faults"]
        assert [f["site"]["job"] for f in receipts] == list(jobs)
        state = "broken"
        if trigger.startswith("control"):
            for field, message in (
                ("missing", "has no receipt"),
                ("position", "does not match"),
                ("job", "does not match"),
            ):
                damaged = deepcopy(log)
                item = next(row for row in damaged if row.get("schedule_faults"))
                if field == "missing":
                    del item["schedule_faults"], item["schedule_halts"]
                elif field == "position":
                    item["schedule_faults"][0]["position"] += 1
                else:
                    item["schedule_faults"][0]["site"]["job"] = "bx"
                    item["schedule_halts"][0] = "bx"
                with pytest.raises(StatechartError, match=message):
                    replay_inputs(Oracle(catalog), damaged)
            with pytest.raises(StatechartError, match="differ from their qualification"):
                attempt = read_attempts(log)[-1].model_copy(
                    update={"kind": "SET_GLOBAL", "payload": {"name": "elsewhere", "value": "yes"}}
                )
                apply_attempt(Oracle(catalog), attempt, decisions=(fault,))
            with pytest.raises(ValidationError, match="flags disagree"):
                ScheduleOperation.model_validate(
                    fault.site.model_dump()
                    | {
                        "decision_context": fault.site.decision_context.model_dump()
                        | {"flags": ["keep_stopped"]}
                    }
                )
            for changes in ({"decision_index": None}, {"operation": "rearm", "start_phase": None}):
                with pytest.raises(ValidationError, match="decision"):
                    ScheduleOperation.model_validate(fault.site.model_dump() | changes)
        engine = await resume_run(catalog, root, clock=clock, adapters=adapters)
        try:
            await engine.run_until_quiescent(OPEN)
            server = ControlServer(engine, root / "unused")
            status = server._status({"job": "ref"})["jobs"]["ref"]
            assert status["schedule_halt"] == fault.model_dump(mode="json")
            answer = server._explain({"job": "ref"})
            assert answer["disposition"] == "halted" and answer["satisfied"] is None
            reply = engine.submit(
                event("CLEAR_SCHEDULE_FAULT", job="ref"),
                Envelope(request_id=state, expect={"job:ref": target.state_rev}),
            )
            await engine.run_until_quiescent(OPEN)
            assert (await reply).code == "schedule_fault_unresolved"
            assert engine.oracle.store.job["ref"] == target
            state = "fixed"
            await clock.wait_until(OPEN + timedelta(seconds=1))
            reply = engine.submit(
                event("CLEAR_SCHEDULE_FAULT", job="ref"),
                Envelope(request_id=state, expect={"job:ref": target.state_rev}),
            )
            await engine.run_until_quiescent(clock.now())
            assert (await reply).decision == "applied"
            row = engine.oracle.store.job["ref"]
            assert row.schedule is None and row.run_number == 0
            assert row.state_rev > target.state_rev
            decisions = [r for r in read_journal(root) if r.get("rec") == "decision"]
            assert any(r.get("code") == "schedule_fault_unresolved" for r in decisions)
            assert any(
                "schedule_release" in r and r["schedule_release"]["due"] is None for r in decisions
            )
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("kind", "broken_store"),
    [
        ("member_window", False),
        ("readmit", False),
        pytest.param("readmit", True, id="readmit-store"),
    ],
)
def test_window_pass_and_queue_scan_halt_the_subject_and_clear_rechecks_it(
    tmp_path, monkeypatch, kind, broken_store
):
    from test_oracle_branches import _QUEUE_TEXT

    if kind == "readmit":
        catalog = lower_source(_QUEUE_TEXT)
        name = "q"
    else:
        catalog = lower_source(
            "insert_job: bx\njob_type: b\n"
            "insert_job: m\njob_type: c\nbox_name: bx\ncommand: x\nmachine: m1\n"
            'condition: v(go) = yes\ndate_conditions: 1\ndays_of_week: all\nstart_times: "11:00"\nrun_window: "10:00-12:00"\n'
        )
        name = "m"
    active = False
    checks = []
    attr = "_admissible" if kind == "readmit" else "_window_side"
    original = getattr(Oracle, attr)

    def checked(self, job_ir, *args, **kwargs):
        if job_ir.name == name and active:
            checks.append(job_ir.name)
            raise KeyError(kind)
        return original(self, job_ir, *args, **kwargs)

    monkeypatch.setattr(Oracle, attr, checked)

    async def run():
        nonlocal active
        engine = start_run(
            catalog,
            tmp_path / "run",
            clock=VirtualClock(OPEN),
            adapters={"CMD": FakeAdapter(default=None)},
        )

        async def send(verb, job, **fields):
            engine.inject(Event(at=OPEN, kind=verb, payload={"job": job, **fields}))
            await engine.run_until_quiescent(OPEN)

        try:
            if kind == "readmit":
                await send("STARTJOB", "h")
                await send("STARTJOB", name)
                assert engine.oracle.store.runtime(name).status == "QUE_WAIT"
                active = True
                await send("STATUS", "h", status="SUCCESS")
                assert engine.oracle.store.runtime("h").status == "SUCCESS"
            else:
                active = True
                await send("STARTJOB", "bx")
                assert engine.oracle.store.runtime("bx").status == "RUNNING"
            row = engine.oracle.store.runtime(name)
            assert row.schedule_halt.site.decision_kind == kind
            assert checks == [name]
            if broken_store:
                prefix = read_journal(engine.run_root)
                error = KeyError("chart store unavailable")

                def unavailable(self, key):
                    raise error

                monkeypatch.setattr(type(engine.oracle.store.machines), "data", unavailable)
                reply = engine.submit(
                    Event(at=OPEN, kind="CLEAR_SCHEDULE_FAULT", payload={"job": name}),
                    Envelope(request_id="broken-store", expect={f"job:{name}": row.state_rev}),
                )
                try:
                    with pytest.raises(KeyError) as stopped:
                        await engine.run_until_quiescent(OPEN)
                    assert stopped.value is error is engine.failure.cause
                    assert engine.oracle.store.runtime(name) == row
                    assert read_journal(engine.run_root) == prefix
                finally:
                    reply.cancel()
                return
            if kind == "readmit":
                await send("ON_HOLD", name)
                await send("OFF_HOLD", name)
                assert engine.oracle.store.runtime(name).status == "QUE_WAIT"
            else:
                await send("STATUS", "bx", status="SUCCESS")
                await send("STARTJOB", "bx")
                assert engine.oracle.store.runtime("bx").run_number == 2
            assert engine.oracle.store.runtime(name).schedule_halt == row.schedule_halt
            assert checks == [name]
            row = engine.oracle.store.runtime(name)
            wrong_phase = "condition" if kind == "member_window" else "window"
            with pytest.raises(ValidationError, match="kind and phase"):
                ScheduleOperation.model_validate(
                    row.schedule_halt.site.model_dump() | {"start_phase": wrong_phase}
                )
            for active in (True, False):
                reply = engine.submit(
                    Event(at=OPEN, kind="CLEAR_SCHEDULE_FAULT", payload={"job": name}),
                    Envelope(request_id=str(active), expect={f"job:{name}": row.state_rev}),
                )
                await engine.run_until_quiescent(OPEN)
                result = await reply
                assert result.code == ("schedule_fault_unresolved" if active else None)
            cleared = engine.oracle.store.runtime(name)
            # A clear creates no start (DL-598); a cleared waiter that fits leaves the queue on
            # the clear's scan (DL-600)
            queued = kind == "readmit"
            assert cleared.run_number == row.run_number + queued
            assert cleared.status == ("RUNNING" if queued else row.status)
            assert cleared.schedule_halt is None
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())


def test_start_after_owed_settlement_recalculates_admission():
    from test_oracle_chart import _SETTLEMENTS

    for jil, events, statuses in _SETTLEMENTS.values():
        oracle = Oracle(lower_source(jil))
        for event in events:
            with oracle.batch(event.at, decisions=()) as batch:
                batch.feed(event)
        assert {job: oracle.store.runtime(job).status for job in statuses} == statuses


# ---- the clear of a queued job scans its queue (DL-600)


def _resource_queue(amount, **jobs):
    """Resource R with `amount` units; each job is `name=(units, priority)`, unset as None."""
    text = f"insert_resource: R\nres_type: R\namount: {amount}\n\n"
    for name, (units, priority) in jobs.items():
        text += f"insert_job: {name}\njob_type: c\ncommand: x\nmachine: m1\n"
        text += f"resources: (R, QUANTITY={units})\n"
        text += "" if priority is None else f"priority: {priority}\n"
        text += "\n"
    return lower_source(text)


def _admission_defect(monkeypatch):
    """The admission of job J fails while global BUG_J is "on": a defect in state alone, which
    replay and a resume read as the live engine did. Returns the list that names the root job
    of each queue scan run as a root item, live, on a fork or on replay."""
    admissible, root_scan = Oracle._admissible, Oracle._root_scan
    scans = []

    def failing(self, job_ir, *args, **kwargs):
        if self.store.global_value(f"BUG_{job_ir.name}") == "on":
            raise KeyError(f"admission of {job_ir.name}")
        return admissible(self, job_ir, *args, **kwargs)

    def counted(self, job, *, keep_stopped):
        scans.append(job)
        return root_scan(self, job, keep_stopped=keep_stopped)

    monkeypatch.setattr(Oracle, "_admissible", failing)
    monkeypatch.setattr(Oracle, "_root_scan", counted)
    return scans


async def _send(engine, verb, **payload):
    engine.inject(Event(at=OPEN, kind=verb, payload=payload))
    await engine.run_until_quiescent(OPEN)


async def _clear(engine, job, request, revision=None):
    if revision is None:
        revision = engine.oracle.store.runtime(job).state_rev
    reply = engine.submit(
        Event(at=OPEN, kind="CLEAR_SCHEDULE_FAULT", payload={"job": job}),
        Envelope(request_id=request, expect={f"job:{job}": revision}),
    )
    await engine.run_until_quiescent(OPEN)
    return await reply


def _rows(engine):
    """Each job's status, run number, hold and halt."""
    return {
        job: (row.status, row.run_number, row.on_hold, row.schedule_halt is not None)
        for job, row in engine.oracle.store.job.items()
    }


def _queue_run(catalog, root, scenario):
    """Run `scenario(engine)` on a fresh engine with inert runs, then stop it."""
    adapters = {"CMD": FakeAdapter(default=None)}

    async def run():
        engine = start_run(catalog, root, clock=VirtualClock(OPEN), adapters=adapters)
        try:
            return await scenario(engine)
        finally:
            await engine.shutdown()
            engine.journal.close()

    return asyncio.run(run())


async def _halt_by_release(engine, job):
    """A scan while the job waits fails its readmission: the job is halted in QUE_WAIT."""
    await _send(engine, "SET_GLOBAL", name=f"BUG_{job}", value="on")
    await _send(engine, "ON_HOLD", job=job)
    await _send(engine, "OFF_HOLD", job=job)
    row = engine.oracle.store.runtime(job)
    assert row.status == "QUE_WAIT" and row.schedule_halt.site.decision_kind == "readmit"
    await _send(engine, "SET_GLOBAL", name=f"BUG_{job}", value="off")


def test_dl600_cleared_waiter_that_fits_leaves_the_queue_live_on_replay_and_resume(
    tmp_path, monkeypatch
):
    """The unit is free and the defect is gone: the queued job leaves the queue in the clear's
    own input, which adds the input, its decision and the run's dispatch. Replay gives the
    same rows. After a stop and a resume the rows are unchanged, and the exact retry of the
    clear returns the recorded decision and applies nothing."""
    catalog = _resource_queue(1, h=(1, None), q=(1, None))
    scans = _admission_defect(monkeypatch)
    root = tmp_path / "run"
    adapters = {"CMD": FakeAdapter(default=None)}

    async def live(engine):
        await _send(engine, "STARTJOB", job="h")
        await _send(engine, "STARTJOB", job="q")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="on")
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="off")
        assert _rows(engine)["q"] == ("QUE_WAIT", 0, False, True)
        revision = engine.oracle.store.runtime("q").state_rev
        before = len(read_journal(root))
        scans.clear()
        result = await _clear(engine, "q", "clear")
        assert result.decision == "applied" and "q" in scans
        assert [r["rec"] for r in read_journal(root)[before:]] == ["input", "decision", "dispatch"]
        assert _rows(engine)["q"] == ("RUNNING", 1, False, False)
        return revision, result, oracle_rows(engine.oracle)

    revision, cleared, rows = _queue_run(catalog, root, live)
    replayed = Oracle(catalog)
    replay_inputs(replayed, read_journal(root))
    assert oracle_rows(replayed) == rows

    async def resumed():
        engine = await resume_run(catalog, root, clock=VirtualClock(OPEN), adapters=adapters)
        try:
            assert oracle_rows(engine.oracle) == rows
            await engine.run_until_quiescent(OPEN)
            settled, log = oracle_rows(engine.oracle), read_journal(root)
            assert await _clear(engine, "q", "clear", revision) == cleared
            assert oracle_rows(engine.oracle) == settled
            assert read_journal(root) == log
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(resumed())


def test_dl600_cleared_waiter_whose_unit_is_held_starts_when_the_holder_ends(tmp_path, monkeypatch):
    catalog = _resource_queue(1, h=(1, None), q=(1, None))
    _admission_defect(monkeypatch)

    async def scenario(engine):
        await _send(engine, "STARTJOB", job="h")
        await _send(engine, "STARTJOB", job="q")
        await _halt_by_release(engine, "q")
        assert (await _clear(engine, "q", "clear")).decision == "applied"
        assert _rows(engine)["q"] == ("QUE_WAIT", 0, False, False)
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        assert _rows(engine)["q"] == ("RUNNING", 1, False, False)

    _queue_run(catalog, tmp_path / "run", scenario)


def test_dl600_a_waiter_failing_in_the_clears_scan_is_halted_in_the_clears_input(
    tmp_path, monkeypatch
):
    """The clear is applied with a readmit receipt for the other waiter, the engine runs and
    replay reads the receipt (DL-598)."""
    catalog = _resource_queue(1, h=(1, None), q=(1, None), q2=(1, None))
    _admission_defect(monkeypatch)
    root = tmp_path / "run"

    async def scenario(engine):
        for job in ("h", "q", "q2"):
            await _send(engine, "STARTJOB", job=job)
        await _halt_by_release(engine, "q")
        await _send(engine, "SET_GLOBAL", name="BUG_q2", value="on")
        assert (await _clear(engine, "q", "clear")).decision == "applied"
        assert engine.failure.cause is None
        assert _rows(engine) == {
            "h": ("RUNNING", 1, False, False),
            "q": ("QUE_WAIT", 0, False, False),
            "q2": ("QUE_WAIT", 0, False, True),
        }
        log = read_journal(root)
        [decision] = [r for r in log if r.get("schedule_release")]
        [receipt] = decision["schedule_faults"]
        site = receipt["site"]
        assert (site["job"], site["operation"], site["decision_kind"]) == (
            "q2",
            "decision",
            "readmit",
        )
        rows = oracle_rows(engine.oracle)
        await _send(engine, "SET_GLOBAL", name="BUG_q2", value="off")
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        assert _rows(engine)["q"] == ("RUNNING", 1, False, False)
        return rows, log

    rows, log = _queue_run(catalog, root, scenario)
    replayed = Oracle(catalog)
    replay_inputs(replayed, log)
    assert oracle_rows(replayed) == rows


def test_dl600_clear_rejected_by_its_own_readmission_runs_no_scan(tmp_path, monkeypatch):
    catalog = _resource_queue(1, h=(1, None), q=(1, None))
    scans = _admission_defect(monkeypatch)
    root = tmp_path / "run"

    async def scenario(engine):
        await _send(engine, "STARTJOB", job="h")
        await _send(engine, "STARTJOB", job="q")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="on")
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        row, before = engine.oracle.store.runtime("q"), len(read_journal(root))
        scans.clear()
        assert (await _clear(engine, "q", "clear")).code == "schedule_fault_unresolved"
        assert scans == []
        assert engine.oracle.store.runtime("q") == row
        assert [r["rec"] for r in read_journal(root)[before:]] == ["input", "decision"]

    _queue_run(catalog, root, scenario)


def test_dl600_clear_of_a_job_outside_the_queue_runs_no_scan(tmp_path, monkeypatch):
    """A clear creates no start (DL-598): a job halted at its own start stays idle, and the
    waiter beside it is not scanned."""
    catalog = _resource_queue(2, h=(1, None), w=(2, None), q=(1, None))
    scans = _admission_defect(monkeypatch)
    root = tmp_path / "run"

    async def scenario(engine):
        await _send(engine, "STARTJOB", job="h")
        await _send(engine, "STARTJOB", job="w")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="on")
        await _send(engine, "STARTJOB", job="q")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="off")
        assert _rows(engine)["q"] == ("INACTIVE", 0, False, True)
        before = len(read_journal(root))
        scans.clear()
        assert (await _clear(engine, "q", "clear")).decision == "applied"
        assert scans == []
        assert [r["rec"] for r in read_journal(root)[before:]] == ["input", "decision"]
        assert _rows(engine) == {
            "h": ("RUNNING", 1, False, False),
            "w": ("QUE_WAIT", 0, False, False),
            "q": ("INACTIVE", 0, False, False),
        }

    _queue_run(catalog, root, scenario)


def test_dl600_clears_scan_keeps_the_queue_order(tmp_path, monkeypatch):
    """q fits alone but a short waiter of higher priority blocks it (DL-255): the clear's scan
    leaves q queued, and the queue then admits the jobs in priority order."""
    catalog = _resource_queue(2, h=(1, None), big=(2, 1), q=(1, 5))
    _admission_defect(monkeypatch)

    async def scenario(engine):
        for job in ("h", "big", "q"):
            await _send(engine, "STARTJOB", job=job)
        assert _rows(engine)["q"] == ("QUE_WAIT", 0, False, False)
        await _halt_by_release(engine, "q")
        assert (await _clear(engine, "q", "clear")).decision == "applied"
        assert _rows(engine) == {
            "h": ("RUNNING", 1, False, False),
            "big": ("QUE_WAIT", 0, False, False),
            "q": ("QUE_WAIT", 0, False, False),
        }
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        assert _rows(engine)["big"] == ("RUNNING", 1, False, False)
        assert _rows(engine)["q"] == ("QUE_WAIT", 0, False, False)
        await _send(engine, "STATUS", job="big", status="SUCCESS")
        assert _rows(engine)["q"] == ("RUNNING", 1, False, False)

    _queue_run(catalog, tmp_path / "run", scenario)


def test_dl600_cleared_waiter_on_hold_stays_queued_and_held(tmp_path, monkeypatch):
    """A held waiter blocks no one and starts nothing (DL-247): the clear's scan keeps it, and
    OFF_HOLD then admits it."""
    catalog = _resource_queue(1, h=(1, None), q=(1, None))
    scans = _admission_defect(monkeypatch)

    async def scenario(engine):
        await _send(engine, "STARTJOB", job="h")
        await _send(engine, "STARTJOB", job="q")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="on")
        await _send(engine, "STATUS", job="h", status="SUCCESS")
        await _send(engine, "SET_GLOBAL", name="BUG_q", value="off")
        await _send(engine, "ON_HOLD", job="q")
        scans.clear()
        assert (await _clear(engine, "q", "clear")).decision == "applied"
        assert "q" in scans
        assert _rows(engine)["q"] == ("QUE_WAIT", 0, True, False)
        await _send(engine, "OFF_HOLD", job="q")
        assert _rows(engine)["q"] == ("RUNNING", 1, False, False)

    _queue_run(catalog, tmp_path / "run", scenario)
