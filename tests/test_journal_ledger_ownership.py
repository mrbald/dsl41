"""Stored work must belong to the same dispatch, first stop and terminal plan."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from store_surgery import append as insert, delete, rows, update as replace
from test_journal_integrity import _bytes_and_sequences, _replace_snapshot
from test_journal_stop_integrity import _refuses_tail, accepted_stop as accepted_stop
from test_journal_stop_integrity import owed_hold as owed_hold

from dsl41.canon import canonical_bytes, decode
from dsl41.runner import outcome_record, plan_record
from dsl41.runner_admission import Attempt, apply_attempt
from dsl41.runner_journal import (
    STORE_NAME,
    Journal,
    StoredStateRefused,
    check_intent,
    encode_snapshot,
    follow_up_done,
    open_reader,
    read_snapshot,
    read_tail,
    replay_store,
)
from dsl41.runner_ledger import STATE_MACHINE_VERSION
from dsl41.runner_store import SqliteStore


@contextmanager
def _writer(root: Path) -> Iterator[Journal]:
    with closing(SqliteStore(root / STORE_NAME)) as store:
        tail = read_tail(store, 0, where=str(root))
        yield Journal(store, open_table=tail.open, position=tail.position)


def _following_input(root: Path) -> int:
    with _writer(root) as journal:
        replay = replay_store(journal.store, where=str(root))
        assert journal.position.last_at is not None
        attempt = Attempt(
            index=replay.replay.frontiers.committed_index + 1,
            at=journal.position.last_at,
            request_id="next-clock-observation",
            fingerprint="next-clock-observation",
            protected_runs=journal.open.protected_runs(),
        )
        traced = replay.oracle.trace_length()
        result = apply_attempt(replay.oracle, attempt)
        seq = journal.next_seq()
        journal.admission(
            attempt,
            result.result,
            transitions=replay.oracle.trace_since(traced)[1],
            rev=replay.replay.rev,
            stop_oracle=replay.oracle,
        )
        return seq


def test_snapshot_requires_an_accepted_cause_for_stop_protection(accepted_stop) -> None:
    root, seq, _ = accepted_stop
    with _writer(root) as journal:
        replay = replay_store(journal.store, where=str(root))
        data = encode_snapshot(
            replay.oracle,
            frontiers=replay.replay.frontiers,
            position=journal.position,
            config_rev=replay.replay.rev,
            open_table=journal.open,
        )
        journal.store.put_snapshot(seq, STATE_MACHINE_VERSION, data)
        assert read_snapshot(journal.store, where=str(root)) is not None
    damaged = decode(data)
    [owner] = damaged["open"]["attempts"]
    assert owner["protects_stop"] and owner["stop"] == "oracle_kill"
    owner["stop"] = "engine_stop"
    assert _replace_snapshot(root, canonical_bytes(damaged)) == seq
    before = _bytes_and_sequences(root)
    with (
        closing(open_reader(root)) as store,
        pytest.raises(
            StoredStateRefused,
            match=rf"snapshot at seq {seq}.*protects_stop names no accepted first stop",
        ),
    ):
        read_snapshot(store, where=str(root))
    assert _bytes_and_sequences(root) == before


@pytest.mark.parametrize("job", ["x", "y", None])
def test_damaged_plan_can_explain_protection_only_for_its_own_dispatch(owed_hold, job) -> None:
    root, plans = owed_hold
    dependent = _following_input(root)
    plan_seq = plans["x"]
    [plan] = [body for found, _, body in rows(root) if found == plan_seq]
    assert plan["job"] == "x"
    replace(root, plan_seq, plan | {"job": job, "plan": "unreadable-plan"})
    before = _bytes_and_sequences(root)
    with closing(open_reader(root)) as store:
        if job == "x":
            [(seq, message)] = replay_store(store, where=str(root)).damaged
            assert seq == plan_seq and "unreadable-plan" in message
        else:
            with pytest.raises(
                StoredStateRefused,
                match=rf"journal record at seq {dependent}.*protected run disagrees",
            ):
                replay_store(store, where=str(root))
    assert _bytes_and_sequences(root) == before


def test_open_stop_input_cannot_claim_an_unopened_attempt(accepted_stop) -> None:
    root, _, _ = accepted_stop
    seq = _following_input(root)
    [body] = [body for found, _, body in rows(root) if found == seq]
    [owner] = body["protected_runs"]
    assert owner["phase"] == "stopping"
    owner["attempt"] = str(uuid4())
    replace(root, seq, body)
    _refuses_tail(root, seq, "input", "protected run disagrees with its open attempt work")


def test_config_intent_cannot_claim_a_second_first_stop(accepted_stop) -> None:
    root, _, receipt = accepted_stop
    at = datetime.fromisoformat(receipt["at"])
    body = {
        "event": "intent",
        "token": "update-after-kill",
        "at": at.isoformat(),
        "stop": [
            {key: receipt[key] for key in ("job", "run_number", "attempt")}
            | {"cause": "update_stop", "protects_stop": True}
        ],
    }
    check_intent(body)
    seq = insert(root, "config", body, at=at)
    _refuses_tail(root, seq, "config", "config first stop does not match the open attempt")


def test_draining_cannot_replace_the_accepted_first_stop(accepted_stop) -> None:
    root, _, receipt = accepted_stop
    at = datetime.fromisoformat(receipt["at"])
    attempt = receipt["attempt"]
    with _writer(root) as journal:
        seq = journal.engine("draining", at, unsettled=[attempt], stops={attempt: receipt["cause"]})
        read_tail(journal.store, 0, where=str(root))
    [body] = [body for found, _, body in rows(root) if found == seq]
    replace(root, seq, body | {"stops": {attempt: "engine_stop"}})
    _refuses_tail(root, seq, "engine", "lifecycle stop changes the accepted first stop cause")


@pytest.fixture
def protected_plan(accepted_stop):
    root, _, receipt = accepted_stop
    at = datetime.fromisoformat(receipt["at"])
    attempt, job, run = (receipt[key] for key in ("attempt", "job", "run_number"))
    status = {"job": job, "run_number": run, "status": "TERMINATED"}
    with _writer(root) as journal:
        seq = journal.append(
            outcome_record(attempt, job, run, "stopped", {}, at, cause=receipt["cause"]),
            plan_record(
                attempt,
                job,
                run,
                "complete",
                [{"step": "feed", "payload": status}],
                at,
                stop_cause=receipt["cause"],
            ),
        )
        read_tail(journal.store, 0, where=str(root))
    return root, seq, at


def test_follow_up_cannot_move_a_protected_attempt_to_another_job(protected_plan) -> None:
    root, seq, _ = protected_plan
    [plan] = [body for found, _, body in rows(root) if found == seq]
    plan["job"] = plan["steps"][0]["payload"]["job"] = "y"
    replace(root, seq, plan)
    _refuses_tail(root, seq, "follow_up", "follow-up first stop disagrees with its job or run")


@pytest.mark.parametrize("damage", ["receipt", "done_sequence", "missing_done"])
def test_terminal_payment_requires_the_exact_open_plan_and_input(protected_plan, damage) -> None:
    root, plan_seq, at = protected_plan
    with _writer(root) as journal:
        replay = replay_store(journal.store, where=str(root))
        terminal = journal.open.terminal_for("x", 1)
        assert terminal is not None and terminal.seq == plan_seq
        attempt = Attempt(
            index=replay.replay.frontiers.committed_index + 1,
            at=at,
            request_id="complete-stopped-run",
            fingerprint="complete-stopped-run",
            kind="STATUS",
            source="adapter",
            payload=terminal.payload,
            protected_runs=journal.open.protected_runs(),
            terminal_step=terminal,
        )
        traced = replay.oracle.trace_length()
        result = apply_attempt(replay.oracle, attempt)
        seq = journal.next_seq()
        paid = journal.admission(
            attempt,
            result.result,
            follow_up_done(terminal.attempt, 0, seq, at),
            transitions=replay.oracle.trace_since(traced)[1],
            rev=replay.replay.rev,
            stop_oracle=replay.oracle,
        )
        assert not read_tail(journal.store, 0, where=str(root)).open.plans
        assert not replay_store(journal.store, where=str(root)).damaged
    if damage == "receipt":
        [body] = [body for found, _, body in rows(root) if found == seq]
        body["terminal_step"]["seq"] += 1
        replace(root, seq, body)
        _refuses_tail(root, seq, "input", "terminal payment disagrees with its exact open plan")
    elif damage == "done_sequence":
        [body] = [body for found, _, body in rows(root) if found == paid]
        replace(root, paid, body | {"seq": plan_seq})
        _refuses_tail(root, paid, "follow_up", "terminal done mark lacks its authorized input")
    else:
        assert delete(root, lambda found, _kind, _body: found == paid) == [paid]
        before = _bytes_and_sequences(root)
        expected = rf"input record at seq {seq} omitted terminal payment"
        with closing(open_reader(root)) as store:
            with pytest.raises(StoredStateRefused, match=expected):
                read_tail(store, 0, where=str(root))
            with pytest.raises(StoredStateRefused, match=expected):
                replay_store(store, where=str(root))
        assert _bytes_and_sequences(root) == before
