"""A resumed journal checks the identity of work accepted before the restart."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from store_surgery import append as insert, rows, update as replace
from test_job_schedule_faults import B_DUE, DUE, OPEN, Wall, _close, _wait
from test_journal_integrity import _bytes_and_sequences
from test_schedule_recovery import Cut

from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine, outcome_record, plan_record
from dsl41.runner_adapters import FakeAdapter, LocalCommandAdapter
from dsl41.runner_admission import Applied, Attempt
from dsl41.runner_clock import VirtualClock
from dsl41.runner_journal import (
    STORE_NAME,
    Journal,
    StoredStateRefused,
    input_record,
    open_reader,
    read_tail,
)
from dsl41.runner_startup import start_run
from dsl41.runner_store import SqliteStore
from dsl41.state_machine import StatechartError


def _refuses_tail(root: Path, seq: int, kind: str, reason: str) -> None:
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(
            StoredStateRefused,
            match=rf"journal record at seq {seq} \({kind}\).*{re.escape(reason)}",
        ),
    ):
        read_tail(store, 0, where=str(root / STORE_NAME))
    assert _bytes_and_sequences(root) == before


@pytest.fixture
def accepted_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, int, dict[str, Any]]:
    root = tmp_path / "run"
    catalog = lower_source(
        "insert_job: x\njob_type: c\ncommand: exec /bin/sleep 30\nmachine: localhost\n\n"
        "insert_job: y\njob_type: c\ncommand: true\nmachine: localhost\n"
    )
    dispatch = Engine._dispatch

    def before_effect(
        self: Engine, applied: Applied, selected: Mapping[int, tuple[int, ...]] | None = None
    ) -> None:
        if applied.kill_emissions:
            raise Cut("accepted KILLJOB before dispatch")
        dispatch(self, applied, selected)

    async def run() -> None:
        clock = Wall()
        clock.at = DUE
        engine = start_run(
            catalog,
            root,
            clock=clock,
            adapters={"CMD": LocalCommandAdapter(grace_seconds=1)},
            hold_open=True,
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=DUE, kind="STARTJOB", payload={"job": "x"}))
            await _wait(loop, lambda: bool(list(root.rglob("spawn.json"))))
            clock.at = B_DUE
            with monkeypatch.context() as scoped:
                scoped.setattr(Engine, "_dispatch", before_effect)
                engine.inject(Event(at=B_DUE, kind="KILLJOB", payload={"job": "x"}))
                with pytest.raises(Cut, match="accepted KILLJOB before dispatch"):
                    await asyncio.wait_for(loop, 10)
        finally:
            await _close(engine, loop)

    asyncio.run(run())
    [(seq, receipt)] = [
        (seq, body)
        for seq, kind, body in rows(root)
        if kind == "engine" and body.get("event") == "attempt_stop_accepted"
    ]
    with closing(open_reader(root)) as store:
        opened = read_tail(store, 0, where=str(root))
        assert opened.open.attempts[receipt["attempt"]].stop == "oracle_kill"
        assert store.last_seq() == seq
    return root, seq, receipt


@pytest.mark.parametrize(
    "damage, reason",
    [
        ("cause", "invalid accepted stop identity"),
        ("input_index", "accepted stop follows no input of that index"),
        ("attempt", "accepted stop has no open attempt"),
        ("job", "accepted stop disagrees with its open attempt"),
        ("duplicate", "attempt already has an accepted first stop"),
    ],
)
def test_restart_refuses_a_corrupted_first_stop(accepted_stop, damage, reason) -> None:
    root, seq, receipt = accepted_stop
    if damage == "duplicate":
        seq = insert(root, "engine", receipt, at=datetime.fromisoformat(receipt["at"]))
    else:
        receipt[damage] = {
            "cause": "update_stop",
            "input_index": receipt["input_index"] + 100,
            "attempt": str(uuid4()),
            "job": "y",
        }[damage]
        replace(root, seq, receipt)
    _refuses_tail(root, seq, "engine", reason)


@pytest.fixture
def owed_hold(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    root = tmp_path / "run"
    catalog = lower_source(
        "insert_job: x\njob_type: c\ncommand: true\n\ninsert_job: y\njob_type: c\ncommand: true\n"
    )

    async def run() -> None:
        engine = start_run(
            catalog, root, clock=VirtualClock(OPEN), adapters={"CMD": FakeAdapter(park={"x", "y"})}
        )
        try:
            for job in ("x", "y"):
                engine.inject(Event(at=OPEN, kind="STARTJOB", payload={"job": job}))
            await engine.run_until_quiescent(OPEN)
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())
    with closing(SqliteStore(root / STORE_NAME)) as store:
        opened = read_tail(store, 0, where=str(root))
        journal = Journal(store, open_table=opened.open, position=opened.position)
        plans = {}
        for attempt in tuple(opened.open.attempts.values()):
            a, job, run = attempt.attempt, attempt.job, attempt.run_number
            hold = {"status": "FAILURE", "cause": "interrupted", "hold": True}
            steps = [{"step": "hold", "payload": {"job": job, "run_number": run, **hold}}]
            plans[job] = journal.append(
                outcome_record(a, job, run, "unobservable", {}, OPEN, cause="quarantined"),
                plan_record(a, job, run, "hold", steps, OPEN),
            )
        assert set(plans) == {"x", "y"}
    return root, plans


def test_restart_refuses_clear_claiming_another_terminal_receipt(owed_hold) -> None:
    root, plans = owed_hold
    with closing(open_reader(root)) as store:
        opened = read_tail(store, 0, where=str(root))
        receipt = opened.open.terminal_for("x", 1)
        assert receipt is not None and receipt.seq == plans["x"]
        assert "ended_at" not in receipt.payload
        last = max(
            record.payload["index"] for _, record in opened.records if record.kind == "input"
        )
    attempt = Attempt(
        index=last + 1,
        at=OPEN,
        request_id="clear-exact-hold",
        fingerprint="clear-exact-hold",
        kind="CLEAR_SCHEDULE_FAULT",
        payload={"job": "x"},
        expect={"job:x": 1},
        source="control",
        clear_terminal=receipt,
    )
    pending = dict(input_record(attempt).payload)
    bad = pending | {"clear_terminal": pending["clear_terminal"] | {"seq": plans["y"]}}
    seq = insert(root, "input", bad, at=OPEN)
    _refuses_tail(root, seq, "input", "clear terminal step disagrees with its exact open plan")


def test_conflicting_unfinished_terminal_steps_refuse_claim(owed_hold) -> None:
    root, plans = owed_hold
    [duplicate] = [body for seq, _, body in rows(root) if seq == plans["y"]]
    duplicate["job"] = duplicate["steps"][0]["payload"]["job"] = "x"
    replace(root, plans["y"], duplicate)
    before = _bytes_and_sequences(root)
    with closing(open_reader(root)) as store:
        opened = read_tail(store, 0, where=str(root))
        with pytest.raises(StatechartError, match=r"x\.1: multiple unfinished terminal steps"):
            opened.open.terminal_for("x", 1)
    assert _bytes_and_sequences(root) == before
