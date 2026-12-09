"""An append is prepare, commit, install (DL-584).

The prepare runs every step that can fail on a record's content before anything is written:
the record's check, the open table's fold, the position's fold, the wire projection and its
encoded size, the readers of the replay and the restart, and the history index row. A batch
whose content fails one is refused: nothing is committed, the store's sequence does not move,
and the journal's open table, position and feeds are as they were. Any other exception leaves
the append as it is. The install assigns what the prepare computed.

Every test here goes through the real store (`SqliteStore`) and compares what the journal shows
(the open table and the position as a snapshot holds them, its seqs, the stored rows, a feed),
never a private copy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dispatch_fixtures import dispatch_record
from hypothesis import HealthCheck, given, settings
from test_run_exit import _serve
from hypothesis import strategies as st

from typer.testing import CliRunner

from dsl41 import cli_run, runner_journal, runner_startup
from dsl41.cli import app
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_config import runtime_profile_from_cli
from dsl41.runner_preflight import PreflightItem
from dsl41.canon import canonical_bytes
from dsl41.ir import lower_source
from dsl41.job_schedule import ScheduleResume
from dsl41.runner import outcome_record, plan_record
from dsl41.runner_adapters import FakeAdapter
from dsl41.oracle import Oracle
from dsl41.runner_admission import Attempt, apply_attempt, fingerprint
from dsl41.runner_clock import EngineError, VirtualClock
from dsl41.runner_journal import (
    AppendRefused,
    Journal,
    OpenTable,
    Position,
    Subscription,
    decision_record,
    discharged_record,
    follow_up_done,
    input_record,
    pending_record,
    read_journal,
    read_records,
    replay_inputs,
)
from dsl41.runner_startup import active_configuration, resume_run, start_run
from dsl41.runner_store import MemoryStore, Record, SqliteStore
from dsl41.state_machine import Executor

T0 = datetime(2026, 7, 1, 8, 0)
T1 = T0 + timedelta(minutes=1)
T9 = T0 + timedelta(minutes=9)
_IDENTITY = {"baseline_id": "b", "clock_domain": "virtual", "state_version": "1"}
_SOLO_JIL = "insert_job: j1\njob_type: c\ncommand: x\nmachine: m1\n"

A1 = "00000000-0000-4000-8000-000000000001"
A2 = "00000000-0000-4000-8000-000000000002"
A3 = "00000000-0000-4000-8000-000000000003"
A4 = "00000000-0000-4000-8000-000000000004"

CHECK = "its check"
OPEN = "the open table's fold"
POSITION = "the position's fold"
WIRE = "its wire projection"
LINE = "its encoded size"
REPLAY = "the readers of the replay and the restart"
INDEX = "its history index row"


def _store(tmp_path: Path) -> Journal:
    path = tmp_path / "engine.db"
    return Journal(SqliteStore(path, identity=_IDENTITY), path=path)


def _rec(
    kind: str, body: dict[str, Any], *, at: datetime = T0, request: str | None = None
) -> Record:
    return Record(at, kind, None, request, body)


def _input(index: int, at: datetime, **fields: Any) -> Record:
    body = {"index": index, "at": at.isoformat(), "request_id": f"r{index}", "fingerprint": "f"}
    return _rec("input", body | fields, at=at)


def _resume(at: datetime, floor: datetime) -> tuple[Record, Record]:
    attempt = Attempt(
        at=at,
        index=1,
        request_id="engine:1",
        fingerprint="f",
        source="scheduler",
        schedule=ScheduleResume(opening=T0, admission_floor=at, floor=floor),
    )
    result = apply_attempt(Oracle(lower_source(_SOLO_JIL)), attempt).result
    return input_record(attempt), decision_record(attempt, result)


def _decision(index: int, **fields: Any) -> Record:
    body = {
        "index": index,
        "request_id": f"r{index}",
        "fingerprint": "f",
        "decision": "applied",
        "reason": None,
        "code": None,
        "revisions": {},
    }
    return _rec("decision", body | fields, request=f"r{index}")


def _applied(**fields: Any) -> Record:
    return _rec("config", {"event": "applied", "rev": 1, "at": T0.isoformat()} | fields)


def _dispatch(job: str, attempt: str, first: int, *, at: datetime = T0, **kw: Any) -> Record:
    record: Record = dispatch_record(
        job, 1, attempt=attempt, spool=None, started_at=at, rev=1, first_dispatch_seq=first, **kw
    )
    return record


def _rerun(at: datetime = T0, attempt: str = A4) -> dict[str, Any]:
    """A `rerun` plan's dispatch step as `Engine._step_body` writes it."""
    env = {"DSL41_SCHEDULED_AT": at.isoformat()}
    return {"step": "dispatch", "attempt": attempt, "ordinal": 2, "env": env, "after": "exit 1"}


def _with(record: Record, **fields: Any) -> Record:
    return replace(record, payload={**record.payload, **fields})


def _without(record: Record, key: str) -> Record:
    return replace(record, payload={k: v for k, v in record.payload.items() if k != key})


def _seed(journal: Journal) -> None:
    """Seed the position, an open attempt, a pending start, a plan and a stopping update."""
    journal.append(_applied())
    journal.append(
        _input(1, T0, kind="STARTJOB", payload={"job": "j1"}, source="control"), _decision(1)
    )
    journal.append(_dispatch("j1", A1, 4))
    journal.append(pending_record("p", 1, T0, T0))
    ended = {"exit_code": 0, "ended_at": "2026-07-01T08:00:30+00:00"}
    step = _rerun()
    journal.append(
        _dispatch("j2", A2, 6),
        outcome_record(A2, "j2", 1, "natural", ended, T0),
        plan_record(A2, "j2", 1, "rerun", [step], T0),
    )
    stop = [{"attempt": A1, "job": "j1", "run_number": 1}]
    journal.append(_rec("config", {"event": "intent", "token": "t1", "stop": stop}))
    journal.append(_rec("engine", {"event": "draining", "at": T0.isoformat(), "unsettled": [A1]}))


def _seen(journal: Journal, feed: Subscription) -> bytes:
    """What the journal shows, as canonical bytes: the open table and the position as the
    snapshot holds them, the update, the floor, the seqs, every stored row and the feed."""
    return canonical_bytes(
        {
            "open": journal.open.to_payload(),
            "update": journal.open.update,
            "floor": journal.open.floor(),
            "position": journal.position.to_payload(),
            "last_seq": journal.last_seq,
            "next_seq": journal.next_seq(),
            "rows": [[seq, r.kind, dict(r.payload)] for seq, r in journal.store.read_from(0)],
            "feed": [feed.backlog_bytes, feed.empty(), feed.state],
        }
    )


def _companions() -> list[Record]:
    """Valid records that change the open table, the position and the feed when committed."""
    return [pending_record("p2", 1, T1, T1), _input(9, T1)]


# ---------------------------------------------------------------- the two probes


def test_a_drop_dated_yesterday_is_refused_and_the_next_append_takes_its_seq(
    tmp_path: Path,
) -> None:
    """A drop with an invalid timestamp leaves the next sequence available (DL-584)."""
    with closing(_store(tmp_path)) as journal:
        bad = _rec(
            "drop", {"at": "yesterday", "kind": "STARTJOB", "payload": {"job": "j"}, "reason": "r"}
        )
        with pytest.raises(AppendRefused, match="failed its check: ValueError: drop at") as refused:
            journal.append(bad)
        assert refused.value.seq == 1 and journal.store.last_seq() == 0 and journal.last_seq == 0
        assert journal.failure.cause is refused.value
        assert journal.append(_applied()) == 1
    assert [seq for seq, _ in read_records(tmp_path)] == [1]


def test_an_input_with_no_index_is_refused_and_the_next_append_takes_its_seq(
    tmp_path: Path,
) -> None:
    """The second probe: an input with no index failed in the wire projection after it had
    committed seq 1."""
    journal = _store(tmp_path)
    bad = _without(_input(1, T0), "index")
    with pytest.raises(AppendRefused, match="its wire projection: KeyError: 'index'"):
        journal.append(bad)
    assert journal.store.last_seq() == 0
    assert journal.append(_input(1, T0), _decision(1)) == 2
    journal.close()
    assert [r["rec"] for r in read_journal(tmp_path)] == ["advance", "decision"]


def test_an_input_with_no_fingerprint_is_refused_before_a_replay_meets_it(
    tmp_path: Path,
) -> None:
    """An input with no `fingerprint` committed and then failed the replay; the prepare reads it
    as the replay does."""
    journal = _store(tmp_path)
    with pytest.raises(
        AppendRefused, match="the readers of the replay and the restart: KeyError: 'fingerprint'"
    ):
        journal.append(_without(_input(1, T0), "fingerprint"))
    assert journal.store.last_seq() == 0
    journal.close()


# ---------------------------------------------------------------- every kind at every step

#: (kind, step, the record that fails there). A kind with no fault at a step is absent: an
#: input, a decision, a pending record and a preflight have no check of their own; only
#: a dispatch, an outcome, a pending record, a plan, a config record and an engine record change
#: the open table; only an input, a drop, a dispatch and an applied config move the position; a
#: dispatch's wire fields are its check's; a drop's and a preflight's wire is their body; the
#: readers of the replay and the restart read an input, a decision, a dispatch (its fields are
#: its check's), a segment and an update intent; only a STATUS input reads a payload for its
#: history index row (a dispatch's and an outcome's job and run need no shape).
_FAULTS: list[tuple[str, str, Callable[[int], Record]]] = [
    ("unknown", CHECK, lambda seq: _rec("tally", {"n": 1})),
    ("dispatch", CHECK, lambda seq: _with(_dispatch("j3", A3, 1), attempt="freehand")),
    ("outcome", CHECK, lambda seq: _rec("outcome", {"attempt": A3, "outcome": "vanished"})),
    ("follow_up", CHECK, lambda seq: plan_record(A3, "j3", 1, "retry", [], T0)),
    ("config", CHECK, lambda seq: _rec("config", {"event": "paused"})),
    ("config", CHECK, lambda seq: _rec("config", {"event": "intent", "restart_boxes": ["b"]})),
    ("engine", CHECK, lambda seq: _rec("engine", {"event": "paused"})),
    ("dispatch", OPEN, lambda seq: _dispatch("j3", A3, 10_000)),
    (
        "outcome",
        OPEN,
        lambda seq: outcome_record(A3, "j3", 1, "natural", {"ended_at": "yesterday"}, T0),
    ),
    (
        "outcome",
        OPEN,
        lambda seq: _rec("outcome", {"attempt": A3, "outcome": "natural", "status": ["x"]}),
    ),
    (
        "dispatch_pending",
        OPEN,
        lambda seq: _without(pending_record("p3", 1, T0, T0), "job"),
    ),
    ("dispatch_pending", OPEN, lambda seq: _with(discharged_record(1, T0), pending="x")),
    ("follow_up", OPEN, lambda seq: _without(plan_record(A3, "j3", 1, "none", [], T0), "attempt")),
    ("follow_up", OPEN, lambda seq: _without(follow_up_done(A3, 0, 1, T0), "attempt")),
    ("config", OPEN, lambda seq: _rec("config", {"event": "intent", "token": "t", "stop": ["x"]})),
    ("engine", OPEN, lambda seq: _rec("engine", {"event": "draining", "stops": "x"})),
    ("input", POSITION, lambda seq: _with(_input(2, T0), at="yesterday")),
    (
        "drop",
        CHECK,
        lambda seq: _rec(
            "drop", {"at": "yesterday", "kind": "STARTJOB", "payload": {"job": "j"}, "reason": ""}
        ),
    ),
    (
        "drop",
        CHECK,
        lambda seq: _rec(
            "drop", {"at": T9.isoformat(), "kind": "STARTJOB", "payload": {}, "reason": ""}
        ),
    ),
    ("config", POSITION, lambda seq: _applied(at="yesterday")),
    ("dispatch", POSITION, lambda seq: _dispatch("j3", A3, seq, at=T1.replace(tzinfo=UTC))),
    ("input", WIRE, lambda seq: _without(_input(2, T0), "index")),
    ("decision", WIRE, lambda seq: _without(_decision(2), "request_id")),
    ("config", WIRE, lambda seq: _applied(woken=5)),
    ("input", LINE, lambda seq: _input(2, T0, kind="STARTJOB", payload={"job": "j", "x": T0})),
    ("decision", LINE, lambda seq: _decision(2, reason=T0, decision="rejected")),
    ("dispatch", LINE, lambda seq: _with(_dispatch("j3", A3, seq), after=T0)),
    (
        "drop",
        LINE,
        lambda seq: _rec(
            "drop", {"at": T0.isoformat(), "kind": "STATUS", "payload": {"x": T0}, "reason": "r"}
        ),
    ),
    ("preflight", LINE, lambda seq: _rec("preflight", {"items": [{"at": T0}]})),
    ("config", LINE, lambda seq: _applied(catalog_hash=T0)),
    ("input", REPLAY, lambda seq: _without(_input(2, T0), "fingerprint")),
    ("input", REPLAY, lambda seq: _input(2, T0, kind="UNKNOWN", source="control")),
    ("decision", REPLAY, lambda seq: _without(_decision(9), "fingerprint")),
    ("decision", REPLAY, lambda seq: _decision(9, request_id="r2")),
    ("decision", REPLAY, lambda seq: _decision(2)),
    ("decision", REPLAY, lambda seq: _decision(2, decision="maybe")),
    ("config", REPLAY, lambda seq: _applied(rev="x")),
    ("config", REPLAY, lambda seq: _without(_applied(), "at")),
    ("config", REPLAY, lambda seq: _applied(woken=[["j"]])),
    ("config", REPLAY, lambda seq: _applied(seeded=[1])),
    (
        "config",
        REPLAY,
        lambda seq: _rec("config", {"event": "intent", "token": "t", "stop": [{"attempt": None}]}),
    ),
    (
        "config",
        REPLAY,
        lambda seq: _rec(
            "config", {"event": "intent", "token": "t", "stop": [{"attempt": A3, "job": "j"}]}
        ),
    ),
    (
        "input",
        INDEX,
        lambda seq: _input(2, T0, kind="STATUS", source="adapter", payload=[["job", "j"]]),
    ),
]


@pytest.mark.parametrize("where", ["first", "last"])
@pytest.mark.parametrize(
    ("kind", "step", "make"), _FAULTS, ids=[f"{k}-{s}-{n}" for n, (k, s, _) in enumerate(_FAULTS)]
)
def test_a_content_fault_at_any_step_refuses_the_whole_batch(
    tmp_path: Path, kind: str, step: str, make: Callable[[int], Record], where: str
) -> None:
    """One content fault, first or last in a batch whose other records are valid and change the
    open table, the position and the feed: the batch is refused at that step, nothing of it is
    committed, and what the journal shows is byte-identical."""
    with closing(_store(tmp_path)) as journal:
        _seed(journal)
        feed = journal.subscribe(Executor())
        before = _seen(journal, feed)
        offset = 0 if where == "first" else len(_companions())
        bad = make(journal.next_seq() + offset)
        batch = [bad, *_companions()] if where == "first" else [*_companions(), bad]
        with pytest.raises(AppendRefused) as refused:
            journal.append(*batch)
        assert refused.value.step == step
        assert refused.value.seq == journal.next_seq() + offset
        assert _seen(journal, feed) == before


def test_a_refused_outcome_leaves_no_end_for_a_later_plan(tmp_path: Path) -> None:
    """The end an outcome leaves for the plan committed with it is state too: an outcome in a
    refused batch leaves none, so a plan appended alone later carries the end it would have
    carried before."""
    journal = _store(tmp_path)
    journal.append(_dispatch("j3", A3, 1))
    ended = outcome_record(A3, "j3", 1, "natural", {"ended_at": "2026-07-01T08:00:30+00:00"}, T0)
    with pytest.raises(AppendRefused):
        journal.append(ended, _rec("tally", {}))
    step = _rerun()
    journal.append(plan_record(A3, "j3", 1, "rerun", [step], T0))
    assert journal.open.plans[A3].ended is None
    assert A3 in journal.open.attempts  # the refused outcome closed nothing
    journal.close()


def test_a_named_refusal_names_the_record_its_seq_and_the_step(tmp_path: Path) -> None:
    """A check that refuses by name, late in a batch, is named like any content fault: the
    record, its place, the seq it would have taken and the step, then the check's own text."""
    journal = _store(tmp_path)
    journal.append(_applied())
    batch = [*_companions(), _rec("engine", {"event": "paused"})]
    with pytest.raises(AppendRefused) as refused:
        journal.append(*batch)
    assert str(refused.value) == (
        "append refused, nothing written: record 3 of 3 (engine, for seq 4) failed its check:"
        " engine record 'paused': this binary knows ['attempt_stop_accepted', 'clean_shutdown',"
        " 'drain_interrupted', 'draining', 'shutdown_during_startup', 'snapshot', 'started',"
        " 'unclean_shutdown']"
    )
    assert isinstance(refused.value.__cause__, EngineError) and refused.value.code is None
    journal.close()


def test_an_indexing_fault_late_in_a_batch_is_named(tmp_path: Path) -> None:
    """A STATUS input whose payload is not a mapping passes the replay's reader (a list of pairs
    makes a dict) and fails its history index row: named, and nothing is written."""
    journal = _store(tmp_path)
    bad = _input(9, T1, kind="STATUS", source="adapter", payload=[["job", "j"]])
    with pytest.raises(AppendRefused) as refused:
        journal.append(pending_record("p2", 1, T1, T1), bad)
    assert str(refused.value) == (
        "append refused, nothing written: record 2 of 2 (input, for seq 2) failed its history"
        " index row: AttributeError: 'list' object has no attribute 'get'"
    )
    assert journal.store.last_seq() == 0 and journal.open.pending == {}
    journal.close()


@pytest.mark.parametrize("fault", [MemoryError, OSError], ids=["memory", "os"])
def test_a_fault_that_is_not_the_record_s_leaves_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: type[Exception]
) -> None:
    """An exception that is not a content fault is not a refusal: it leaves the append as
    itself, sets the latch as any append fault does (DL-563), and nothing is written."""
    journal = _store(tmp_path)

    def failing(wire: object) -> int:
        raise fault("test: not the record's fault")

    monkeypatch.setattr(runner_journal, "_wire_size", failing)
    with pytest.raises(fault) as raised:
        journal.append(_applied())
    assert not isinstance(raised.value, AppendRefused)
    assert journal.failure.cause is raised.value and journal.store.last_seq() == 0
    journal.close()


# ---------------------------------------------------------------- a batch reads its own records


def test_a_later_record_reads_the_staged_effect_of_an_earlier_one(tmp_path: Path) -> None:
    """In one batch: a dispatch, its outcome and its plan (the plan carries the outcome's end); a
    pending start and its discharge; a RESUME with a later downtime floor, and a drop after its
    admission. The fold stores the latest record instant."""
    journal = _store(tmp_path)
    journal.append(_applied())
    ended = {"ended_at": "2026-07-01T08:00:30+00:00"}
    step = _rerun()
    first = journal.next_seq()
    journal.append(
        _dispatch("j3", A3, first),
        outcome_record(A3, "j3", 1, "natural", ended, T0),
        plan_record(A3, "j3", 1, "rerun", [step], T0),
        pending_record("p", 1, T0, T0),
        discharged_record(first + 3, T0),
        *_resume(T0, T9),
        _rec(
            "drop",
            {"at": T1.isoformat(), "kind": "STARTJOB", "payload": {"job": "j2"}, "reason": "r"},
        ),
    )
    assert journal.open.plans[A3].ended == "2026-07-01T08:00:30"
    assert journal.open.attempts == {} and journal.open.pending == {}
    assert journal.position.to_payload() == {"last_at": T1.isoformat()}
    _assert_equals_replay(journal)
    journal.close()


def test_a_replacement_that_disagrees_with_its_staged_first_attempt_is_refused(
    tmp_path: Path,
) -> None:
    """A second attempt of the same run must keep the first's dispatch seq (DL-447). The first
    attempt is in the same batch, so only its staged effect can show the disagreement."""
    journal = _store(tmp_path)
    first = journal.next_seq()
    replacement = _dispatch("j3", A4, first + 1, ordinal=2)
    with pytest.raises(AppendRefused, match="replacement changes S") as refused:
        journal.append(_dispatch("j3", A3, first), replacement)
    assert refused.value.step == OPEN and journal.store.last_seq() == 0
    assert journal.open.dispatches == {}
    journal.close()


def test_the_downtime_floor_and_older_drops_do_not_move_the_durable_stamp(tmp_path: Path) -> None:
    """A RESUME records a separate downtime floor. The position follows committed times."""
    with closing(_store(tmp_path)) as journal:
        journal.append(*_resume(T0, T9))
        assert journal.position.last_at == T0
        journal.append(_input(2, T1), _decision(2))
        journal.drop(Event(at=T0, kind="STATUS", payload={"job": "j1"}), "pre-admission refusal")
        assert journal.position.to_payload() == {"last_at": T1.isoformat()}
        _assert_equals_replay(journal)


# ---------------------------------------------------------------- the check runs once


def test_the_record_check_runs_once_per_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 6: one check per record, for the kinds the wire carries and the ones it does not."""
    calls: list[str] = []
    check = runner_journal.check_record

    def counted(record: Record) -> None:
        calls.append(record.kind)
        check(record)

    monkeypatch.setattr(runner_journal, "check_record", counted)
    journal = _store(tmp_path)
    batch = [
        _applied(),
        _input(1, T0),
        _decision(1),
        _dispatch("j3", A3, 4),
        outcome_record(A3, "j3", 1, "natural", {}, T0),
        plan_record(A3, "j3", 1, "none", [], T0),
        pending_record("p", 1, T0, T0),
        _rec("engine", {"event": "started", "at": T0.isoformat()}),
    ]
    journal.append(*batch)
    assert calls == [record.kind for record in batch]
    journal.close()


# ---------------------------------------------------------------- a restart reads a clean store


def test_a_restart_after_a_refused_append_reads_a_clean_store(tmp_path: Path) -> None:
    """The first probe on an engine's own store: the refused drop sets the failure latch as any
    append fault does (DL-563), and the store holds nothing of it, so the restart replays and
    starts. Before, the drop was committed and every start stopped on it."""

    async def scenario() -> None:
        root = tmp_path / "run"
        clock = VirtualClock(start=T0)
        adapters = {"CMD": FakeAdapter(default=None)}
        engine = start_run(lower_source(_SOLO_JIL), root, clock=clock, adapters=adapters)
        journal = engine.journal
        assert journal is not None
        last = journal.last_seq
        bad = _rec("drop", {"at": "yesterday", "kind": "STARTJOB", "payload": {}, "reason": "r"})
        with pytest.raises(AppendRefused):
            journal.append(bad)
        assert engine.failure.is_set and journal.store.last_seq() == last
        await engine.shutdown()
        journal.close()
        engine = await resume_run(
            active_configuration(root).catalog, root, clock=clock, adapters=adapters
        )
        try:
            await engine.run_until_quiescent(T0)
            assert engine.journal is not None and not engine.failure.is_set
            assert all(r.kind != "drop" for _, r in engine.journal.store.read_from(0))
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------- the property


def _assert_equals_replay(journal: Journal) -> None:
    """What the journal installed equals a restart's fold of the stored records, and its feeds'
    records equal a replay's wire projection."""
    table, position = OpenTable(), Position()
    for seq, record in journal.store.read_from(0):
        table.note(seq, record)
        position.note(record)
    assert table.to_payload() == journal.open.to_payload()
    assert table.update == journal.open.update
    assert position.to_payload() == journal.position.to_payload()


#: The property's catalog: the jobs its STARTJOB inputs name.
_ABC_JIL = "".join(f"insert_job: {job}\njob_type: c\ncommand: x\nmachine: m1\n" for job in "abc")


@st.composite
def _batches(draw: st.DrawFn) -> tuple[list[list[Record]], Oracle]:
    """Valid batches of every kind, built over a model of what the records before them leave:
    attempts dispatched and not ended, ended attempts with no plan, open plans, pending starts,
    an update in STOPPING. An admission is applied to a live oracle, as the engine applies it,
    and its decision is the one the oracle gave; the oracle comes back with the batches.
    Instants repeat; an input's instant never goes back."""
    oracle = Oracle(lower_source(_ABC_JIL))
    batches: list[list[Record]] = []
    seq = 1
    index = 1
    serial = 0
    now = T0
    open_attempts: list[tuple[str, str]] = []
    ended: list[tuple[str, str]] = []
    plans: list[str] = []
    pending: list[int] = []
    token: str | None = None
    for _ in range(draw(st.integers(1, 6))):
        batch: list[Record] = []
        for _ in range(draw(st.integers(1, 5))):
            at = T0 + timedelta(minutes=draw(st.integers(0, 3)))
            choice = draw(st.sampled_from(range(12)))
            before = len(batch)
            if choice == 0:
                now = max(now, at)
                kind = "STARTJOB" if draw(st.booleans()) else None
                payload = {"job": draw(st.sampled_from("abc"))} if kind else {}
                source = draw(st.sampled_from(["scheduler", "control"])) if kind else None
                attempt = Attempt(
                    index=index,
                    at=now,
                    request_id=f"r{index}",
                    fingerprint=fingerprint(
                        baseline_id="", kind=kind, payload=payload, source=source
                    ),
                    kind=kind,
                    payload=payload,
                    source=source,
                )
                result = apply_attempt(oracle, attempt).result
                batch += [input_record(attempt), decision_record(attempt, result)]
                index += 1
            elif choice == 1:
                serial += 1
                run_id = f"00000000-0000-4000-8000-{serial:012d}"
                job = f"j{serial}"
                batch.append(_dispatch(job, run_id, seq, at=at))
                open_attempts.append((run_id, job))
            elif choice == 2 and open_attempts:
                run_id, job = open_attempts.pop(draw(st.integers(0, len(open_attempts) - 1)))
                status = {"ended_at": at.isoformat()} if draw(st.booleans()) else {}
                batch.append(outcome_record(run_id, job, 1, "natural", status, at))
                ended.append((run_id, job))
            elif choice == 3 and ended:
                run_id, job = ended.pop()
                step = _rerun(at, f"00000000-0000-4000-9000-{serial:012d}")
                batch.append(plan_record(run_id, job, 1, "rerun", [step], at))
                plans.append(run_id)
            elif choice == 4 and plans:
                batch.append(follow_up_done(plans.pop(0), 0, seq - 1, at))
            elif choice == 5:
                batch.append(pending_record("p", 1, at, at))
                pending.append(seq)
            elif choice == 6 and pending:
                batch.append(discharged_record(pending.pop(0), at))
            elif choice == 7:
                stop = [{"attempt": a, "job": j, "run_number": 1} for a, j in open_attempts[:1]]
                token = f"t{seq}"
                batch.append(_rec("config", {"event": "intent", "token": token, "stop": stop}))
            elif choice == 8:
                batch.append(_applied(at=at.isoformat(), token=token))
            elif choice == 9:
                event = draw(st.sampled_from(["draining", "clean_shutdown", "started"]))
                unsettled = [a for a, _ in open_attempts]
                fields = {"unsettled": unsettled, "stops": dict.fromkeys(unsettled, "engine_stop")}
                body = {"event": event, "at": at.isoformat()}
                batch.append(_rec("engine", body | (fields if event != "started" else {})))
            elif choice == 10:
                items = [{"severity": "WARN", "code": "c", "job": None, "message": "m"}]
                batch.append(_rec("preflight", {"items": items}, at=at))
            else:
                body = {"at": at.isoformat(), "kind": "STARTJOB", "payload": {"job": "d"}}
                batch.append(_rec("drop", body | {"reason": "missed"}))
            seq += len(batch) - before
        batches.append(batch)
    return batches, oracle


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_batches())
def test_prepare_then_install_equals_the_fold_of_a_replay(
    generated: tuple[list[list[Record]], Oracle],
) -> None:
    """For generated valid batches: what the appends installed equals a restart's fold of the
    stored records; a replay of the stored inputs through a fresh oracle reaches the live
    oracle's rows; and what a feed received equals the wire projection the replay reads."""
    batches, live = generated
    journal = Journal(MemoryStore())
    feed = journal.subscribe(Executor())
    for batch in batches:
        journal.append(*batch)
    _assert_equals_replay(journal)
    received = []
    while not feed.empty():
        received.append(feed.get_nowait())
    wires = read_journal(journal.store)
    assert received == wires
    replayed = Oracle(lower_source(_ABC_JIL))
    replay_inputs(replayed, wires, rev=1)
    assert replayed.store.job == live.store.job


# ---------------------------------------------------------------- what a refusal ends with

_RUN_JIL = "insert_job: j\njob_type: c\ncommand: x\nmachine: localhost\n"
_WARN = PreflightItem(severity="WARN", code="test-warning", message="a warning")


def _bad_preflight(self: Journal, items: list[PreflightItem], at: datetime) -> None:
    """The preflight record's writer, giving it a value the wire cannot encode."""
    self.append(Record(at, "preflight", None, None, {"items": [{"at": at}]}))


def _run(root: Path, *, resume: bool = False, warns: list[PreflightItem] | None = None) -> int:
    """`dsl41 run` through its own entry point, on a one-job estate, ended by what it meets."""

    async def run() -> int:
        serving = cli_run._serve_run(
            lower_source(_RUN_JIL), root, resume, warns or [], profile=runtime_profile_from_cli()
        )
        return await asyncio.wait_for(serving, 60.0)

    return asyncio.run(run())


def test_run_refuses_a_start_whose_genesis_record_is_refused(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A content fault in a record `dsl41 run` appends before its loop is deterministic, so the
    start is refused with exit 2, which the unit does not restart (DL-584)."""
    real = runner_startup._config_applied

    def config_applied(*args: Any) -> Record:
        return _with(real(*args), at="yesterday")

    monkeypatch.setattr(runner_startup, "_config_applied", config_applied)
    assert _run(short_root / "root") == 2
    assert "failed the position's fold" in capsys.readouterr().err


def test_run_refuses_a_start_whose_preflight_record_is_refused(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The start's preflight record, appended before the loop: exit 2 (DL-584)."""
    monkeypatch.setattr(Journal, "preflight", _bad_preflight)
    assert _run(short_root / "root", warns=[_WARN]) == 2
    assert "failed its encoded size" in capsys.readouterr().err


def test_a_refused_append_in_the_loop_fails_the_engine_with_exit_1(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In the loop a refused append is an append fault like any other: the latch, then exit 1
    (DL-563)."""
    real = Engine._next_work

    def next_work(self: Engine, *args: Any) -> Any:
        assert self.journal is not None
        self.journal.append(_rec("drop", {"at": "yesterday", "kind": "X", "payload": {}}))
        return real(self, *args)

    monkeypatch.setattr(Engine, "_next_work", next_work)
    assert _run(short_root / "root") == 1
    assert "engine failed: append refused" in capsys.readouterr().err


def test_a_refused_append_in_the_restart_s_catch_up_is_exit_1_and_the_store_stays_clean(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restart appends its own records in the loop's catch-up: a refused one is exit 1, as in
    the loop. Nothing of it is stored, so the next start serves."""
    root = short_root / "root"
    real = runner_startup._record_start

    def record_start(engine: Engine, *args: Any) -> None:
        real(engine, *args)
        assert engine.journal is not None
        # A malformed pre-admission refusal cannot enter the current journal.
        engine.journal.drop(Event(at=datetime(2100, 1, 1), kind="STARTJOB", payload={}), "test")

    with monkeypatch.context() as patched:
        assert _serve(patched, root) == 0  # up, then the unit's stop
    rows = len(read_records(root))
    monkeypatch.setattr(runner_startup, "_record_start", record_start)
    assert _run(root, resume=True) == 1
    assert (
        "failed its check: ValueError: STARTJOB drop must name its job" in capsys.readouterr().err
    )
    assert len(read_records(root)) > rows
    assert all(r.kind != "drop" for _, r in read_records(root))


def test_rehearse_refuses_a_genesis_record_it_cannot_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A content fault in a record `rehearse` appends at genesis is a refusal like its other
    named genesis refusals: exit 2, naming the record (DL-584; it was a traceback, exit 1).
    Nothing reaches the journal. The configuration row, written before that append in its own
    transaction, is there."""
    jil = tmp_path / "jobs.jil"
    jil.write_text(_RUN_JIL)
    real = runner_startup._config_applied

    def config_applied(*args: Any) -> Record:
        return _with(real(*args), at="yesterday")

    monkeypatch.setattr(runner_startup, "_config_applied", config_applied)
    root = tmp_path / "run"
    args = ["rehearse", str(jil), "--start", "2026-07-01T00:00:00", "--hours", "0.01"]
    result = CliRunner().invoke(app, [*args, "--run-root", str(root)])
    assert result.exit_code == 2, result.output
    assert (
        "append refused, nothing written: record 1 of 1 (config, for seq 1) failed the"
        " position's fold" in result.output
    )
    store = SqliteStore(root / "engine.db", read_only=True)
    try:
        assert store.last_seq() == 0 and store.current_config_rev() == 1
    finally:
        store.close()


def test_rehearse_keeps_its_exit_for_a_refused_preflight_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rehearse` has its own exit rules: its preflight record's refusal is uncaught there, exit
    1, as any fault of that append was before."""
    jil = tmp_path / "jobs.jil"
    jil.write_text(_RUN_JIL)
    monkeypatch.setattr(cli_run, "_preflight_or_exit", lambda *args, **kwargs: [_WARN])
    monkeypatch.setattr(Journal, "preflight", _bad_preflight)
    args = ["rehearse", str(jil), "--start", "2026-07-01T00:00:00", "--hours", "0.01"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, AppendRefused)
