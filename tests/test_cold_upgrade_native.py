"""The native v30 reader can recover work across a v29 journal cutoff."""

from __future__ import annotations

import asyncio
import base64
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from reload_fixtures import prepare_estate, write_config
from test_update_watches import (
    NEW_S,
    OLD_S,
    T0,
    _close,
    _drained_update,
    _journal,
    _launches,
    _Procs,
    _restarted,
    _resume,
)

from dsl41 import main_config
from dsl41.canon import canonical_bytes, decode
from dsl41.cold_upgrade import storage
from dsl41.runner_journal import StoredStateRefused, decode_snapshot, open_reader
from dsl41.runner_config import Configuration
from dsl41.runner_ledger import STATE_MACHINE_VERSION


def test_native_cut_requires_the_stored_main_config_source_views(tmp_path: Path) -> None:
    write_config(tmp_path)
    jobs = tmp_path / "jobs.jil"
    jobs.write_text("insert_job: j\njob_type: c\ncommand: true\n")
    estate = prepare_estate(tmp_path)
    capture = main_config.encoded_parts(estate)
    applied = Configuration(
        catalog=estate.catalog, profile=main_config.profile_of(estate), source_capture=capture
    )
    jobs.write_text("the applied source views no longer match disk\n")
    storage._check_main_config_capture(applied, where="native cut")

    metadata = decode(base64.b64decode(capture[main_config.CAPTURE]))
    del metadata["absent_exceptions"]
    for parts, reason in [
        ({}, "requires a stored main-config capture"),
        ({**capture, main_config.CAPTURE: "!"}, "unreadable stored main-config capture"),
        (
            {**capture, main_config.CAPTURE: base64.b64encode(canonical_bytes(metadata)).decode()},
            "unreadable stored main-config capture.*absent_exceptions",
        ),
    ]:
        with pytest.raises((RuntimeError, ValueError), match=reason):
            storage._check_main_config_capture(
                applied.model_copy(update={"source_capture": parts}), where="cut"
            )


def _legacy_anchor(raw: dict[str, Any]) -> dict[str, Any]:
    """Give the native fixture's same stop boundary the v29 wire shapes."""
    old = deepcopy(raw)
    old["state_version"] = 29
    old["position"].update(frontier=old["position"]["last_at"], ticks=[])
    del old["oracle"]["schedule_seq"], old["oracle"]["schedule_floor"]
    for row in old["oracle"]["jobs"].values():
        row.pop("stop_waiting", None)
    opened = old["open"]
    opened.pop("stop_owner_hash", None)
    for attempt in opened["attempts"]:
        attempt.pop("protects_stop", None)
    for plan in opened["plans"]:
        plan.pop("stop_cause", None)
        plan.pop("time_before_terminal", None)
    return old


def test_native_cut_resumes_one_watch_and_replaces_the_changed_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_drained_update(tmp_path, monkeypatch, "current", launches))
    assert seen["stopped"] == ("STOPPED", "clean_shutdown", 2, [])

    root = tmp_path / "run"
    with closing(open_reader(root)) as reader:
        saved = reader.latest_snapshot()
        assert saved is not None
        cut = saved.seq
        source = _legacy_anchor(decode(saved.data))
        [change] = [
            seq
            for seq, record in reader.read_kind("config", 0, cut)
            if "w" in record.payload.get("changed", [])
        ]
    with storage.inspect(root / "engine.db") as db:
        assert db.execute("SELECT MIN(seq) FROM journal").fetchone()[0] < change < cut

    with closing(sqlite3.connect(root / "engine.db")) as db:
        db.execute(
            "UPDATE snapshots SET state_version = 29, data = ? WHERE seq = ?",
            (canonical_bytes(source), cut),
        )
        db.commit()
    raw, _ = storage.prepare_snapshot(
        root,
        {
            "snapshot_seq": cut,
            "frontier": source["position"]["frontier"],
            "decided": [],
            "jobs": sorted(source["oracle"]["jobs"]),
            "native": True,
            "watch_changes": {"w": change},
        },
    )
    payload = canonical_bytes(raw)
    converted = decode_snapshot(cut, payload, where="native cut")
    assert set(converted.runs) == {"j", "k", "v", "w"}
    assert converted.open.to_payload()["watch_changes"] == {"w": change}
    assert set(converted.open.attempts) == {seen["v"], seen["w"]}
    assert {plan.job for plan in converted.open.plans.values()} == {"j", "k"}
    owed = {plan.job: plan.steps[0] for plan in converted.open.plans.values()}
    old = converted.open.attempts[seen["w"]]
    converted.open.attempts[seen["w"]] = replace(old, seq=change + 1)
    assert "watch_changes" not in converted.open.to_payload()

    for malformed, reason in [
        (None, "names no earlier open attempt"),
        ({"w": True}, "names no earlier open attempt"),
        ({"missing": change}, "names no earlier open attempt"),
        ({"w": cut + 1}, "lies beyond its sequence"),
    ]:
        corrupt = deepcopy(raw)
        corrupt["open"]["watch_changes"] = malformed
        with pytest.raises(StoredStateRefused, match=reason):
            decode_snapshot(cut, canonical_bytes(corrupt), where="corrupt native cut")

    with closing(sqlite3.connect(root / "engine.db")) as db:
        db.execute(
            "UPDATE snapshots SET state_version = ?, data = ? WHERE seq = ?",
            (STATE_MACHINE_VERSION, payload, cut),
        )
        db.execute("DELETE FROM snapshots WHERE seq < ?", (cut,))
        db.execute("DELETE FROM journal WHERE seq < ?", (cut,))
        db.commit()
    at = T0 + timedelta(minutes=10)

    async def cut_before_catch_up() -> int:
        engine = await _resume(tmp_path, at, "stable")
        try:
            assert not engine.started.is_set()
            assert seen["w"] in engine.journal.open.attempts
            return engine.take_snapshot()
        finally:
            await engine.shutdown()
            _close(engine)

    second = asyncio.run(cut_before_catch_up())
    with closing(open_reader(root)) as reader:
        snapshot = reader.latest_snapshot()
        assert snapshot is not None and snapshot.seq == second > cut
        reopened = decode_snapshot(second, snapshot.data, where="second native snapshot")
        assert reopened.open.watch_changes == {"w": change}
        assert seen["w"] in reopened.open.attempts and not launches

    restart = asyncio.run(_restarted(tmp_path, at))
    journal = _journal(tmp_path)
    [replacement] = [
        body
        for kind, body in journal
        if kind == "follow_up" and body["attempt"] == seen["w"] and body["event"] == "plan"
    ]
    assert replacement["plan"] == "rerun"
    [step] = replacement["steps"]
    assert step["ordinal"] == 2
    replaced = step["attempt"]
    watches = [launch for launch in launches if launch[0] in ("v", "w")]
    assert sorted(watches) == sorted([("v", 1, seen["v"], OLD_S), ("w", 1, replaced, NEW_S)])
    assert restart["done"] == {"v": ("SUCCESS", 1), "w": ("SUCCESS", 1)}
    for job, step in owed.items():
        [new] = [row for kind, row in journal if kind == "dispatch" and row["job"] == job]
        assert (new["attempt"], new["ordinal"]) == (step["attempt"], step["ordinal"])
