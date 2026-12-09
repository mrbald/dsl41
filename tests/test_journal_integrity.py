"""The v30 journal refuses corrupted scheduler facts before moving durable evidence."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from reload_fixtures import prepare_estate
from store_surgery import rows, update as rewrite
from test_job_schedule_edits import DUE, EDIT, OPEN, close, definition, start, update
from test_schedule_record_validation import native_fault as native_fault
from test_update_wiring import Estate

from dsl41 import main_config
from dsl41.canon import canonical_bytes, decode
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import EngineError, VirtualClock
from dsl41.runner_journal import (
    STORE_NAME,
    StoredStateRefused,
    open_reader,
    read_snapshot,
    replay_store,
)
from dsl41.runner_startup import resume_run
from dsl41.runner_ledger import STATE_MACHINE_VERSION
from dsl41.runner_store import SqliteStore


def _db(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(root / STORE_NAME, isolation_level=None)


def _bytes_and_sequences(root: Path) -> tuple[list[tuple[Any, ...]], ...]:
    with closing(_db(root)) as db:
        return tuple(
            db.execute(sql).fetchall()
            for sql in (
                "SELECT seq, kind, payload FROM journal ORDER BY seq",
                "SELECT seq, state_version, data FROM snapshots ORDER BY seq",
                "SELECT name, seq FROM sqlite_sequence ORDER BY name",
                "SELECT key, value FROM meta ORDER BY key",
            )
        )


def _replace_snapshot(root: Path, data: bytes) -> int:
    with closing(_db(root)) as db:
        (seq,) = db.execute("SELECT max(seq) FROM snapshots").fetchone()
        assert seq is not None
        db.execute("UPDATE snapshots SET data = ? WHERE seq = ?", (data, seq))
    return seq


@pytest.fixture
def scheduled_root(tmp_path: Path) -> tuple[Path, bytes]:
    text = definition(when="09:00") + (
        '\ninsert_job: z\njob_type: c\ncommand: true\ndate_conditions: 1\nstart_times: "09:00"\n'
    )
    estate = Estate(tmp_path, text)

    async def scenario() -> tuple[Path, bytes]:
        engine = start(tmp_path, estate)
        try:
            await engine.run_until_quiescent(OPEN)
            engine.take_snapshot()
            snapshot = engine.journal.store.latest_snapshot()
            assert snapshot is not None
            return engine.run_root, snapshot.data
        finally:
            await close(engine)

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "damage", ["missing_seq", "missing_floor", "no_floor", "used_token", "future_token", "running"]
)
def test_snapshot_refuses_broken_occurrence_ownership(
    scheduled_root: tuple[Path, bytes], damage: str
) -> None:
    root, data = scheduled_root
    saved = decode(data)
    facts = saved["oracle"]
    pending = facts["jobs"]["x"]["schedule"]["pending"]
    other = facts["jobs"]["z"]["schedule"]["pending"]
    assert pending["token"] != other["token"]
    if damage == "missing_seq":
        del facts["schedule_seq"]
        reason = "missing v30 snapshot oracle.schedule_seq"
    elif damage == "missing_floor":
        del facts["schedule_floor"]
        reason = "missing v30 snapshot oracle.schedule_floor"
    else:
        reason = "invalid pending schedule occurrence"
        if damage == "no_floor":
            facts["schedule_floor"] = None
        elif damage == "used_token":
            other["token"] = pending["token"]
        elif damage == "future_token":
            pending["token"] = facts["schedule_seq"] + 1
        else:
            facts["jobs"]["x"]["status"] = "RUNNING"
    seq = _replace_snapshot(root, canonical_bytes(saved))
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(StoredStateRefused, match=rf"snapshot at seq {seq}.*{re.escape(reason)}"),
    ):
        read_snapshot(store, where=str(root / STORE_NAME))
    assert _bytes_and_sequences(root) == before


def test_snapshot_refuses_a_halt_owned_by_another_job(native_fault) -> None:
    root, data, _ = native_fault
    with closing(SqliteStore(root / STORE_NAME)) as store:
        store.put_snapshot(store.last_seq(), STATE_MACHINE_VERSION, data)
    with closing(open_reader(root)) as store:
        intact = read_snapshot(store, where=str(root / STORE_NAME))
        assert intact is not None and intact.rows.jobs["A"].schedule_halt is not None
    saved = decode(data)
    halt = saved["oracle"]["jobs"]["A"]["schedule"]["halt"]
    assert halt["site"]["job"] == "A"
    halt["site"]["job"] = "B"
    seq = _replace_snapshot(root, canonical_bytes(saved))
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(
            StoredStateRefused, match=rf"snapshot at seq {seq}.*invalid schedule halt for 'A'"
        ),
    ):
        read_snapshot(store, where=str(root / STORE_NAME))
    assert _bytes_and_sequences(root) == before


@pytest.mark.parametrize("field", ["schedule_settlements", "schedule_revisions"])
def test_replay_refuses_a_forged_schedule_swap_receipt(tmp_path: Path, field: str) -> None:
    estate = Estate(tmp_path, definition(when="09:00"))

    async def scenario() -> Path:
        engine = start(tmp_path, estate)
        try:
            await engine.run_until_quiescent(DUE)
            assert engine.oracle.store.job["x"].armed
            await update(engine, estate, definition(when="18:00"))
            return engine.run_root
        finally:
            await close(engine)

    root = asyncio.run(scenario())
    with closing(open_reader(root)) as store:
        assert replay_store(store, where=str(root)).replay.rev == 2
    [(seq, segment)] = [
        (n, body)
        for n, kind, body in rows(root)
        if kind == "config" and body.get("event") == "applied" and body["rev"] == 2
    ]
    if field == "schedule_settlements":
        segment[field] = [
            {
                "job": "x",
                "reason": "swap",
                "count": 91,
                "first": DUE.isoformat(),
                "last": EDIT.isoformat(),
            }
        ]
        reason = "schedule settlement changed"
    else:
        segment[field] = {"x": 91}
        reason = "schedule revisions changed"
    rewrite(root, seq, segment)
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(EngineError, match=rf"replay diverged at configuration rev 2: {reason}"),
    ):
        replay_store(store, where=str(root))
    assert _bytes_and_sequences(root) == before


def test_replay_refuses_a_resume_bound_to_another_configuration(tmp_path: Path) -> None:
    estate = Estate(tmp_path, definition(when="09:00"))

    async def scenario() -> Path:
        engine = start(tmp_path, estate)
        try:
            await engine.run_until_quiescent(OPEN)
        finally:
            await close(engine)
        prepared = prepare_estate(estate.dir)
        at = OPEN + timedelta(seconds=1)
        resumed = await resume_run(
            prepared.catalog,
            engine.run_root,
            clock=VirtualClock(at),
            adapters={"CMD": FakeAdapter()},
            declared=main_config.profile_of(prepared),
            enable_schedules=True,
        )
        try:
            await resumed.run_until_quiescent(at)
            return resumed.run_root
        finally:
            await close(resumed)

    root = asyncio.run(scenario())
    with closing(open_reader(root)) as store:
        assert replay_store(store, where=str(root)).replay.rev == 1
    [(seq, attempt)] = [
        (n, body)
        for n, kind, body in rows(root)
        if kind == "input"
        and body.get("schedule", {}).get("action") == "resume"
        and not body["schedule"]["genesis"]
    ]
    attempt["schedule"]["configuration"] = 2
    rewrite(root, seq, attempt)
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(
            EngineError, match=rf"RESUME probe configuration differs at input {attempt['index']}"
        ),
    ):
        replay_store(store, where=str(root))
    assert _bytes_and_sequences(root) == before


def test_replay_store_refuses_foreign_version_before_a_fold(
    scheduled_root: tuple[Path, bytes],
) -> None:
    root, _ = scheduled_root
    with closing(_db(root)) as db:
        db.execute("UPDATE meta SET value = '29' WHERE key = 'state_version'")
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(EngineError, match="state version 29 requires its own replay build"),
    ):
        replay_store(store, where=str(root))
    assert _bytes_and_sequences(root) == before
