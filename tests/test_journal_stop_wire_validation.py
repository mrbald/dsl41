"""Refusals at the journal's record and replay boundaries."""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy

import pytest
from store_surgery import rows, update
from test_engine_stops_cookie import PGID, T0, _Procs
from test_runner_journal import _journal, ev
from test_update_owned_processes import INACTIVE, _observed, _stopping
from test_update_settlement import SIGNALED, _close, _engine, _estate, _jil, _plan, _request

from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.reload_update import Admitted
from dsl41.runner_config import oracle_reading
from dsl41.runner_journal import (
    StoredStateRefused,
    load_configuration,
    open_reader,
    oracle_rows,
    read_offline,
    replay_inputs,
    replay_store,
)


@pytest.mark.parametrize(
    "field, invalid, message",
    [
        ("kind", "", "drop kind must be nonempty text"),
        ("payload", [], "drop payload must be an object"),
        ("reason", 1, "drop reason must be text"),
    ],
)
def test_offline_reader_reports_only_the_damaged_drop(tmp_path, field, invalid, message):
    with closing(_journal(tmp_path)) as journal:
        journal.drop(ev("STARTJOB", job="first"), "first refused")
        journal.drop(ev("STARTJOB", 1, job="second"), "second refused")
    with closing(open_reader(tmp_path)) as store:
        genuine = read_offline(store, 0, where="drop records")
    assert not genuine.damaged and len(genuine.wires) == 2
    [(seq, _, first), _] = rows(tmp_path)
    update(tmp_path, seq, first | {field: invalid})
    with closing(open_reader(tmp_path)) as store:
        damaged = read_offline(store, 0, where="drop records")
    assert damaged.wires == genuine.wires[1:]
    [(refused, diagnostic)] = damaged.damaged
    assert refused == seq and message in diagnostic


@pytest.fixture
def written_stop(tmp_path, monkeypatch):
    """An observed attempt takes its config stop and leaves an actual outcome and plan."""
    _Procs(monkeypatch)

    async def scenario():
        engine = _engine(tmp_path, _jil({"j": "sleep 30"}))
        try:
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": "j"}))
            await engine.run_until_quiescent(T0)
            attempt, wrapper = _observed(engine, "j", PGID)
            assert wrapper is not None
            engine.inject(Event(at=T0, kind="STATUS", payload=INACTIVE))
            await engine.run_until_quiescent(T0)
            _estate(tmp_path, _jil({"j": "sleep 31"}))
            answer = await _request(engine, _plan(engine, tmp_path))
            assert isinstance(answer.decision, Admitted)
            await _stopping(engine, attempt)
            engine.attempts.status_recorded(attempt, SIGNALED)
            wrapper.cancel()
            await engine.run_until_quiescent(T0)
            assert engine.config_rev == 2
            return oracle_rows(engine.oracle)
        finally:
            engine.stops.cancel_all()
            await engine.shutdown()
            _close(engine)

    live = asyncio.run(scenario())
    root = tmp_path / "run"
    with closing(open_reader(root)) as store:
        assert oracle_rows(replay_store(store, where="genuine first stop").oracle) == live
    return root


@pytest.mark.parametrize(
    "field, message",
    [
        ("protects_stop", "protects_stop must name a first observed update stop"),
        ("stop_cause", "stop_cause does not name an accepted first stop"),
        (
            "time_before_terminal",
            "time_before_terminal requires a terminal plan without a first stop",
        ),
    ],
)
def test_replay_refuses_malformed_persisted_first_stop(written_stop, field, message):
    journal = rows(written_stop)
    if field == "protects_stop":
        [(seq, _, body)] = [
            row for row in journal if (row[1], row[2].get("event")) == ("config", "intent")
        ]
        [entry] = body["stop"]
        assert entry["protects_stop"] is True
        entry[field] = False
    else:
        [(seq, _, body)] = [
            row for row in journal if (row[1], row[2].get("event")) == ("follow_up", "plan")
        ]
        assert body["stop_cause"] == "update_stop"
        [outcome] = [outcome for _, kind, outcome in journal if kind == "outcome"]
        body[field] = "engine_stop" if field == "stop_cause" else outcome["at"]
    update(written_stop, seq, body)
    damaged = rows(written_stop)
    with closing(open_reader(written_stop)) as store:
        with pytest.raises(StoredStateRefused, match=message) as refused:
            replay_store(store, where="damaged first stop")
    assert f"journal record at seq {seq}" in str(refused.value)
    assert rows(written_stop) == damaged


def test_standalone_stop_projection_rejects_a_phase_mismatch(written_stop):
    with closing(open_reader(written_stop)) as store:
        wires = read_offline(store, 0, where="first stop projection").wires
        cfg = load_configuration(store, 1, where="first stop projection")
    damaged = deepcopy(wires)
    [stop] = [row for row in damaged if row["rec"] == "job_stop" and row["waiting"]]
    assert [owner["phase"] for owner in stop["owners"]] == ["stopping"]
    prefix = Oracle(cfg.catalog, **oracle_reading(cfg.profile))
    replay_inputs(prefix, damaged[: damaged.index(stop)])
    stop["waiting"] = False
    refused = Oracle(cfg.catalog, **oracle_reading(cfg.profile))
    with pytest.raises(ValueError, match="job stop projection disagrees with its first-stop facts"):
        replay_inputs(refused, damaged)
    assert oracle_rows(refused) == oracle_rows(prefix)
