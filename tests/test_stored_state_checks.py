"""Stored state that does not read refuses the start, by name (DL-585; BUG-74, BUG-75, BUG-115).

A start decodes and checks what it cannot run without (the snapshot, the journal tail, the
stored plan, the configuration rows) before it activates anything. A value that does not read
or breaks an invariant refuses the start as an `EngineError`, exit 2, naming the file, the
record and the field; nothing is written and no socket is bound. Auxiliary data keeps its
fallbacks, and a fault of the machine keeps its code.

The run roots are written by a live engine (in process, with a scripted adapter, so no
process runs), then one value is damaged through the store file's own SQLite connection, then
the engine starts on it. Repaired, the same root starts.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dispatch_fixtures import dispatch_record
from store_surgery import rows
from test_restart import _SIGTERMED, _jil, _open, _restart, _resume, _write
from test_run_exit import _JIL as _SERVED_JIL
from test_run_exit import _serve
from typer.testing import CliRunner

from dsl41 import cli_run, runner_runs
from dsl41.canon import canonical_bytes, decode
from dsl41.cli import app
from dsl41.ir import lower_source
from dsl41.oracle_state import Event, check_carried_rows
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import Frontiers
from dsl41.runner_clock import EngineError, RealClock, VirtualClock
from dsl41.runner_config import EngineSettings, runtime_profile_from_cli
from dsl41.runner_control import ControlServer
from dsl41.runner_journal import (
    check_record,
    STORE_NAME,
    Journal,
    OpenTable,
    StoredStateRefused,
    Tail,
    decode_snapshot,
    oracle_rows,
    read_tail,
    restore_oracle,
)
from dsl41.runner_ledger import LeaderLock
from dsl41.runner_startup import _watch_changes, active_configuration, start_run
from dsl41.runner_store import Record, SqliteStore

T0 = datetime(2026, 7, 1, 8, 0)

#: A timestamp that parses and has no UTC instant (an earlier build could store it).
_NO_UTC = "0001-01-01T00:00:00+01:00"

#: A one-unit resource two jobs queue on, and a job that completes.
_JIL = """insert_resource: R
res_type: R
amount: 1

insert_job: hold
job_type: c
machine: localhost
command: x
resources: (R, QUANTITY=1)
term_run_time: 600

insert_job: wait
job_type: c
machine: localhost
command: x
resources: (R, QUANTITY=1)

insert_job: done
job_type: c
machine: localhost
command: x
"""


def _adapters() -> dict[str, Any]:
    """`hold` runs on and keeps the unit; `done` completes at once."""
    return {"CMD": FakeAdapter(park={"hold", "wait"})}


def _settled(engine: Engine) -> bool:
    job = engine.oracle.store.job
    if engine.journal is None or engine.journal.open.plans or engine.journal.open.pending:
        return False
    statuses = (job["hold"].status, job["wait"].status, job["done"].status)
    return statuses == ("RUNNING", "QUE_WAIT", "SUCCESS")


def _written(root: Path, *, snapshot: bool, then: Callable[[Engine], None] | None = None) -> None:
    """A run root a live engine wrote and then died in: `hold` RUNNING on the unit with its
    run-time timer armed, `wait` QUE_WAIT behind it with rank 1, `done` SUCCESS through its
    plan's feed; with `snapshot`, a snapshot of all of it, else every record is the tail."""

    async def write() -> None:
        # the launch profile `dsl41 run` gives, so `dsl41 run` starts on the root again
        engine = start_run(
            lower_source(_JIL),
            root,
            clock=RealClock(),
            adapters=_adapters(),
            launched=runtime_profile_from_cli(),
        )
        at = engine.clock.now()
        for job in ("hold", "wait", "done"):
            engine.inject(Event(at=at, kind="STARTJOB", payload={"job": job}))
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            async with asyncio.timeout(30):
                while not _settled(engine):
                    await asyncio.sleep(0.01)
        finally:
            loop.cancel()
            with suppress(asyncio.CancelledError):
                await loop
        if snapshot:
            engine.take_snapshot()
        if then is not None:
            then(engine)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()  # the engine dies: no shutdown record

    asyncio.run(write())


@contextmanager
def _db(root: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(root / STORE_NAME, isolation_level=None)) as db:
        yield db


_COLUMN = {"journal": ("payload", "seq"), "snapshots": ("data", "seq"), "configs": ("data", "rev")}


def _damage(
    root: Path, table: str, key: int, change: Callable[[Any], Any], *, digest: bool = False
) -> Callable[[], None]:
    """Change one stored row's decoded value through the store file's connection: `change`
    edits it in place, or answers the raw value to store. With `digest`, a configuration row's
    recorded digest is made to match the new bytes. Answers the repair."""
    column, where = _COLUMN[table]
    with _db(root) as db:
        (data,) = db.execute(f"SELECT {column} FROM {table} WHERE {where} = ?", (key,)).fetchone()
        (recorded,) = (
            db.execute("SELECT digest FROM configs WHERE rev = ?", (key,)).fetchone()
            if table == "configs"
            else (None,)
        )
        body = decode(bytes(data))
        damaged = change(body)
        new = damaged if isinstance(damaged, (bytes, str)) else canonical_bytes(body)
        db.execute(f"UPDATE {table} SET {column} = ? WHERE {where} = ?", (new, key))
        if digest:
            made = "sha256:" + hashlib.sha256(new).hexdigest()
            db.execute("UPDATE configs SET digest = ? WHERE rev = ?", (made, key))

    def repair() -> None:
        with _db(root) as db:
            db.execute(f"UPDATE {table} SET {column} = ? WHERE {where} = ?", (data, key))
            if digest:
                db.execute("UPDATE configs SET digest = ? WHERE rev = ?", (recorded, key))

    return repair


def _latest_snapshot(root: Path) -> int:
    with _db(root) as db:
        (seq,) = db.execute("SELECT max(seq) FROM snapshots").fetchone()
    assert seq is not None
    return int(seq)


def _seq(root: Path, kind: str, **match: Any) -> int:
    [seq] = [
        s
        for s, k, b in rows(root)
        if k == kind and all(b.get(key) == value for key, value in match.items())
    ]
    return seq


def _state(root: Path) -> tuple[object, ...]:
    """Every row of every table of the store, and the lock's note: what a refused start leaves
    as it found it."""
    with _db(root) as db:
        names = [n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        tables = tuple(db.execute(f"SELECT * FROM {name}").fetchall() for name in sorted(names))
    return tables, (root / "leader.lock").read_bytes()


def _start(
    root: Path, monkeypatch: pytest.MonkeyPatch, jil: str = _JIL, *, serve: bool = False
) -> tuple[int, list[Path]]:
    """`dsl41 run` on `root` through its own entry point: the exit code, and the sockets it
    began to bind. With `serve`, the start is expected to reach its socket, and is then stopped
    as SIGTERM stops it, once the restart's catch-up is done."""
    bound: list[Path] = []
    real = ControlServer.start

    async def start(self: ControlServer) -> None:
        bound.append(self.path)
        await real(self)

    monkeypatch.setattr(ControlServer, "start", start)
    if serve:
        _stop_once_serving(monkeypatch)

    async def run() -> int:
        serving = cli_run._serve_run(
            lower_source(jil), root, True, [], profile=runtime_profile_from_cli()
        )
        return await asyncio.wait_for(serving, 60.0)

    return asyncio.run(run()), bound


def _stop_once_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the engine as SIGTERM does once `run` has seen it started: after a restart's
    catch-up, with the control socket bound."""
    real = cli_run._await_started

    async def await_started(engine: Any, loop_task: Any) -> bool:
        started = await real(engine, loop_task)
        if started:
            asyncio.get_running_loop().call_soon(engine.request_stop)
        return started

    monkeypatch.setattr(cli_run, "_await_started", await_started)


def _starts(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`dsl41 run` starts on `root` again: it reaches its socket and stops cleanly."""
    code, bound = _start(root, monkeypatch, serve=True)
    assert (code, bound) == (0, [root / "control.sock"])


# ---------------------------------------------------------------- `dsl41 run`, each kind


def _rank(body: Any) -> None:
    body["oracle"]["jobs"]["wait"]["waiter_seq"] = 2


def _counter(body: Any) -> None:
    body["oracle"]["enqueue_counter"] = True


def _frontier(body: Any) -> None:
    body["frontiers"]["committed_index"] = -1


def _evidence(body: Any) -> None:
    body["evidence"] = {"done": {"attempt": "done.1.1"}}


def _ended(body: Any) -> None:
    body["status"]["ended_at"] = "yesterday"


def _feed(body: Any) -> None:
    body["steps"][0]["payload"]["run_number"] = 2


def _profile(body: Any) -> None:
    body["profile"] = 5


#: (case, snapshot, table, the row's key, the damage, what the refusal names)
_KINDS: list[tuple[str, bool, str, Callable[[Path], int], Callable[[Any], Any], list[str]]] = [
    (
        "snapshot-rank",
        True,
        "snapshots",
        _latest_snapshot,
        _rank,
        ["snapshot at seq", "jobs['wait'].waiter_seq 2 is above enqueue_counter 1"],
    ),
    (
        "snapshot-counter",
        True,
        "snapshots",
        _latest_snapshot,
        _counter,
        ["snapshot at seq", "enqueue_counter is True"],
    ),
    (
        "snapshot-frontier",
        True,
        "snapshots",
        _latest_snapshot,
        _frontier,
        ["snapshot at seq", "frontiers.committed_index is -1"],
    ),
    (
        "snapshot-evidence",
        True,
        "snapshots",
        _latest_snapshot,
        _evidence,
        ["snapshot at seq", "evidence['done'] holds no run_number"],
    ),
    (
        "tail-ended-at",
        False,
        "journal",
        lambda root: _seq(root, "outcome", job="done"),
        _ended,
        ["journal record at seq", "(outcome)", "status.ended_at 'yesterday'"],
    ),
    (
        "tail-ended-at-number",
        False,
        "journal",
        lambda root: _seq(root, "outcome", job="done"),
        lambda body: body["status"].update(ended_at=7),
        ["journal record at seq", "(outcome)", "status.ended_at 7 is not"],
    ),
    (
        "tail-ended-at-no-utc",
        False,
        "journal",
        lambda root: _seq(root, "outcome", job="done"),
        lambda body: body["status"].update(ended_at=_NO_UTC),
        ["journal record at seq", "(outcome)", f"status.ended_at '{_NO_UTC}' has no UTC instant"],
    ),
    (
        "tail-feed-step",
        False,
        "journal",
        lambda root: _seq(root, "follow_up", event="plan", job="done"),
        _feed,
        ["journal record at seq", "(follow_up)", "feed step payload run_number 2"],
    ),
    (
        "tail-undecodable",
        False,
        "journal",
        lambda root: _seq(root, "outcome", job="done"),
        lambda body: b"\xff",
        ["journal record at seq", "does not decode"],
    ),
    (
        "config-row-digest",
        False,
        "configs",
        lambda root: 1,
        _profile,
        ["configuration rev 1 does not match its recorded digest"],
    ),
    (
        "snapshot-text",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: '{"x": 1}',
        ["unreadable snapshot", "holds str, not the bytes the store keeps"],
    ),
    (
        "config-text",
        False,
        "configs",
        lambda root: 1,
        lambda body: '{"x": 1}',
        ["unreadable configuration rev 1", "holds str, not the bytes"],
    ),
    (
        "snapshot-position",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: body["position"].update(last_at=None),
        ["snapshot at seq", "position last_at is null"],
    ),
]


@pytest.mark.parametrize(
    ("snapshot", "table", "key", "damage", "named"),
    [case[1:] for case in _KINDS],
    ids=[case[0] for case in _KINDS],
)
def test_a_damaged_value_refuses_the_start_by_name_and_the_repaired_root_starts(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    snapshot: bool,
    table: str,
    key: Callable[[Path], int],
    damage: Callable[[Any], Any],
    named: list[str],
) -> None:
    """One damaged value of each kind of authoritative state: `dsl41 run` exits 2 with a
    message naming the store file, the record and the field; nothing is written and no socket
    is bound. With the value repaired, the start passes."""
    root = short_root / "root"
    _written(root, snapshot=snapshot)
    found = key(root)
    repair = _damage(root, table, found, damage)
    before = _state(root)
    code, bound = _start(root, monkeypatch)
    err = capsys.readouterr().err
    assert (code, bound) == (2, []), err
    assert _state(root) == before
    assert str(root / STORE_NAME) in err
    for text in named:
        assert text in err, err
    if table == "journal":
        assert f"seq {found}" in err
    assert "escalate this line as a dsl41 fault" in err
    repair()
    _starts(root, monkeypatch)


@pytest.mark.parametrize("locked", [True, False], ids=["lock-file", "no-lock-file"])
def test_a_start_after_a_clean_stop_refuses_a_damaged_snapshot(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locked: bool,
) -> None:
    """A root `dsl41 run` stopped cleanly, its drain's snapshot then damaged: the next start is
    refused by name. With no lock file the validation before the lock refuses, and no lock file
    is made (DL-433)."""
    root = short_root / "root"
    assert _serve(monkeypatch, root) == 0
    _damage(root, "snapshots", _latest_snapshot(root), _counter)
    if not locked:
        (root / "leader.lock").unlink()
    code, bound = _start(root, monkeypatch, _SERVED_JIL)
    err = capsys.readouterr().err
    assert (code, bound) == (2, []), err
    assert "enqueue_counter is True" in err
    assert (root / "leader.lock").exists() is locked


def test_run_config_reads_the_same_checks(short_root: Path) -> None:
    """`run --config` reads the applied configuration's rev from the same checked records."""
    root = short_root / "root"
    _written(root, snapshot=False)
    _damage(root, "journal", _seq(root, "outcome", job="done"), _ended)
    with pytest.raises(StoredStateRefused, match="status.ended_at 'yesterday'"):
        active_configuration(root)


def test_a_fault_of_the_machine_keeps_its_code(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A locked database at the tail's read is the machine's fault, not the content's: it
    leaves as itself, exit 1 with its traceback, as before, and is not named as unreadable."""
    root = short_root / "root"
    _written(root, snapshot=False)

    def locked(self: SqliteStore, seq: int) -> Iterator[tuple[int, Record]]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(SqliteStore, "read_from", locked)
    code, bound = _start(root, monkeypatch)
    err = capsys.readouterr().err
    assert (code, bound) == (1, [])
    assert "database is locked" in err and "unreadable" not in err


# ---------------------------------------------------------------- the snapshot's invariants


def _snapshot(root: Path) -> tuple[int, Any]:
    with closing(SqliteStore(root / STORE_NAME, read_only=True)) as store:
        stored = store.latest_snapshot()
    assert stored is not None
    return stored.seq, decode(stored.data)


def _queued(body: Any) -> None:
    body["oracle"]["jobs"]["done"] |= {"status": "QUE_WAIT", "waiter_seq": 1}
    body["oracle"]["enqueue_counter"] = 2


def _timer_twice(body: Any) -> None:
    body["oracle"]["timers"].append(list(body["oracle"]["timers"][0]))
    body["oracle"]["timer_seq"] = 2


def _plan(**damage: Any) -> Callable[[Any], None]:
    """An open plan in the snapshot, as the open table holds the feed plan of `done`."""

    def put(body: Any) -> None:
        step = {"step": "feed", "payload": {"job": "done", "run_number": 1, "exit_code": 0}}
        plan = {"seq": 3, "attempt": "x", "job": "done", "run_number": 1, "plan": "complete"}
        plan |= {"steps": [step], "done": [], "ended": None}
        for key, value in damage.items():
            if key == "payload":
                step["payload"] |= value
            else:
                plan[key] = value
        body["open"]["plans"] = [plan]

    return put


def _pending(**damage: Any) -> Callable[[Any], None]:
    """A pending start in the snapshot's open table, as a `dispatch_pending` record leaves it."""

    def put(body: Any) -> None:
        pending = {"seq": 3, "job": "done", "run_number": 2, "scheduled_at": T0.isoformat()}
        body["open"]["pending"] = [pending | damage]

    return put


def _set(path: str, value: Any) -> Callable[[Any], None]:
    """Set the value at a dotted path of the snapshot's body."""

    def put(body: Any) -> None:
        *parents, last = path.split(".")
        for part in parents:
            body = body[int(part)] if isinstance(body, list) else body[part]
        if isinstance(body, list):
            body[int(last)] = value
        else:
            body[last] = value

    return put


#: (case, the damage, what the refusal names)
_INVARIANTS: list[tuple[str, Callable[[Any], None], str]] = [
    ("counter-negative", _set("oracle.enqueue_counter", -1), "enqueue_counter is -1"),
    ("counter-text", _set("oracle.enqueue_counter", "1"), "enqueue_counter is '1'"),
    ("timer-seq-bool", _set("oracle.timer_seq", True), "timer_seq is True"),
    ("consumed-negative", _set("oracle.consumed", {"R": -1}), "consumed['R'] is -1"),
    ("consumed-bool", _set("oracle.consumed", {"R": False}), "consumed['R'] is False"),
    ("run-number-bool", _set("oracle.jobs.done.run_number", True), "run_number is True"),
    ("state-rev-negative", _set("oracle.jobs.hold.state_rev", -1), "state_rev is -1"),
    ("queued-no-rank", _set("oracle.jobs.wait.waiter_seq", None), "waiter_seq is None"),
    ("rank-zero", _set("oracle.jobs.wait.waiter_seq", 0), "waiter_seq is 0"),
    ("rank-bool", _set("oracle.jobs.wait.waiter_seq", True), "waiter_seq is True"),
    ("rank-not-queued", _set("oracle.jobs.hold.waiter_seq", 1), "held only by a QUE_WAIT"),
    ("rank-twice", _queued, "is also"),
    ("tombstone-rank", _set("oracle.tombstones", {"gone": {"waiter_seq": 1}}), "tombstones"),
    ("timer-token-zero", _set("oracle.timers.0.1", 0), "timers[0] token is 0"),
    ("timer-token-high", _set("oracle.timers.0.1", 2), "above timer_seq 1"),
    ("timer-token-twice", _timer_twice, "another timer's token"),
    ("frontier-bool", _set("frontiers.applied_index", True), "frontiers.applied_index is True"),
    ("evidence-run", _set("evidence", {"done": {"run_number": 0}}), "evidence['done']"),
    ("plan-ended", _plan(ended="yesterday"), "plan ended 'yesterday'"),
    ("plan-step-job", _plan(payload={"job": "hold"}), "feed step payload job 'hold'"),
    ("plan-step-field", _plan(payload={"hold": True}), "feed step payload hold True"),
    ("counter-type", _set("oracle.consumed", [1]), "consumed is list, not an object"),
    ("global-rev", _set("oracle.globals_", {"g": {"value": "v", "state_rev": -1}}), "state_rev"),
    ("global-row", _set("oracle.globals_", {"g": 5}), "globals_['g'] is int, not a row"),
    ("global-tombstone", _set("oracle.global_tombstones", {"g": True}), "['g'] is True"),
    ("row-type", _set("oracle.jobs.done", 5), "jobs['done'] is int, not a row"),
    ("timers-type", _set("oracle.timers", 5), "timers is int, not a list"),
    ("timer-entry", _set("oracle.timers.0", [1, 2]), "timers[0] is not a (due, token, event)"),
    ("evidence-type", _set("evidence", [1]), "evidence is list, not an object"),
    ("plan-seq", _plan(seq=0), "plan seq is 0"),
    ("plan-attempt", _plan(attempt=5), "plan attempt 5 or job"),
    ("plan-run", _plan(run_number=0, payload={"run_number": 0}), "plan run_number is 0"),
    ("plan-evidence", _plan(evidence=5), "follow_up plan evidence 5 names no interruption"),
    ("plan-end-zone", _plan(ended="2026-07-01T08:00:00+00:00"), "carries a zone"),
    ("evidence-kind", _set("evidence", {"done": {"run_number": 1}}), "no interruption kind"),
    ("period", _set("oracle.period_id", 0), "period_id is 0"),
    ("seeded-rev", _set("oracle.seeded", {"g": ["v", True]}), "seeded['g'] rev is True"),
    ("seeded-pair", _set("oracle.seeded", {"g": "v"}), "not a (value, rev) pair"),
    ("config-rev", _set("config_rev", True), "config_rev is True"),
    ("update-type", _set("update", 5), "update is int, not an object or null"),
    ("plan-step-type", _plan(steps=[5]), "follow_up step 5"),
    ("plan-payload-type", _plan(steps=[{"step": "feed", "payload": 5}]), "payload 5 is not"),
    ("pending-seq", _pending(seq=0), "pending seq is 0"),
    ("pending-job", _pending(job=""), "pending job is ''"),
    ("pending-run", _pending(run_number=True), "pending run_number is True"),
    ("pending-at-type", _pending(scheduled_at=5), "pending scheduled_at is 5"),
    (
        "pending-at",
        _set("open.pending", [{"seq": 3, "job": "done", "run_number": 2, "scheduled_at": "x"}]),
        "pending scheduled_at 'x'",
    ),
]


@pytest.mark.parametrize(
    ("damage", "named"), [case[1:] for case in _INVARIANTS], ids=[c[0] for c in _INVARIANTS]
)
def test_a_snapshot_that_breaks_an_invariant_is_refused_by_name(
    tmp_path: Path, damage: Callable[[Any], None], named: str
) -> None:
    """BUG-74 and the rest of the snapshot: allocators, counters, spent units and frontiers are
    integers, not booleans and not negative, refused before a model could coerce them; a rank
    exactly on a QUE_WAIT row of the catalog, positive, distinct and within its allocator;
    timer tokens likewise, apart from the ranks; the held evidence, the open plans and the
    pending starts as the restart reads them."""
    root = tmp_path / "root"
    _written(root, snapshot=True)
    seq, body = _snapshot(root)
    damage(body)
    with pytest.raises(StoredStateRefused, match=f"unreadable snapshot at seq {seq}") as refused:
        decode_snapshot(seq, canonical_bytes(body), where="engine.db")
    assert named in str(refused.value)


def test_the_snapshots_the_engine_writes_pass(tmp_path: Path) -> None:
    """The engine's own snapshot reads back, its open plan included; a waiter's rank and a
    timer's token may be equal, since the two are checked apart. A job an update removed while
    it queued keeps QUE_WAIT in its tombstone with no rank (`RuntimeState.retire_job`), and that
    row is not refused."""
    root = tmp_path / "root"
    _written(root, snapshot=True)
    seq, body = _snapshot(root)
    assert body["oracle"]["jobs"]["wait"]["waiter_seq"] == body["oracle"]["timers"][0][1] == 1
    snapshot = decode_snapshot(seq, canonical_bytes(body), where="engine.db")
    _plan()(body)
    _pending()(body)
    decode_snapshot(seq, canonical_bytes(body), where="engine.db")
    held = {"run_number": 1, "attempt": "done.1.1", "kind": "stopped"}
    _set("evidence", {"done": held})(body)
    assert decode_snapshot(seq, canonical_bytes(body), where="engine.db").evidence == {"done": held}
    oracle = restore_oracle(lower_source(_JIL), snapshot.rows)
    oracle.store.retire_job("wait", None)
    rows_ = oracle_rows(oracle)
    assert rows_["tombstones"]["wait"]["status"] == "QUE_WAIT"
    assert rows_["tombstones"]["wait"]["waiter_seq"] is None
    check_carried_rows(rows_)


def _breaks_allocator(engine: Engine) -> None:
    engine.oracle.store._enqueue_counter = 0


def _breaks_frontier(engine: Engine) -> None:
    engine.frontiers = Frontiers.model_construct(committed_index=-1, applied_index=-1, at=None)


@pytest.mark.parametrize(
    ("damage", "named"),
    [(_breaks_allocator, "above enqueue_counter 0"), (_breaks_frontier, "committed_index is -1")],
    ids=["allocator", "frontier"],
)
def test_a_snapshot_its_own_start_would_refuse_is_not_written(
    damage: Callable[[Engine], None], named: str
) -> None:
    """At the write the engine reads the snapshot's bytes back as a restart reads them: one
    that does not read is the engine's fault. `take_snapshot` raises with the latch set, as a
    failed store write does, and the snapshot stored before stays the latest (DL-563)."""

    async def scenario() -> Engine:
        engine = start_run(
            lower_source(_JIL), None, clock=VirtualClock(start=T0), adapters=_adapters()
        )
        for job in ("hold", "wait"):
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        return engine

    engine = asyncio.run(scenario())
    assert engine.journal is not None
    first = engine.take_snapshot()
    engine.journal.engine("started", T0, config_rev=1, instance="i")
    damage(engine)
    with pytest.raises(StoredStateRefused, match=named) as refused:
        engine.take_snapshot()
    assert "this snapshot was not stored and the earlier one stays" in str(refused.value)
    assert engine.journal.failure.is_set
    latest = engine.journal.store.latest_snapshot()
    assert latest is not None and latest.seq == first


def test_a_snapshot_with_no_instant_is_not_written_and_the_root_starts_from_the_last(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the write a null `position.last_at` is refused as the start refuses it: the latch is
    set, no snapshot is stored, and the next start runs from the snapshot stored before."""
    root = short_root / "root"
    seen: list[object] = []

    def then(engine: Engine) -> None:
        assert engine.journal is not None
        first = engine.journal.store.latest_snapshot()
        engine.journal.preflight([], engine.now_present())
        engine.journal.position.last_at = None  # the engine's own fault, made by hand
        with pytest.raises(StoredStateRefused, match="null last_at"):
            engine.take_snapshot()
        latest = engine.journal.store.latest_snapshot()
        seen.append((engine.journal.failure.is_set, first is not None and latest == first))

    _written(root, snapshot=True, then=then)
    assert seen == [(True, True)]
    _starts(root, monkeypatch)


def test_a_covered_record_s_payload_does_not_decide_the_start(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest instant is read from the rows' stamps alone: a record the snapshot covers,
    its payload damaged and its stamp the newest, does not keep the root down."""
    root = short_root / "root"
    _written(root, snapshot=True)
    with _db(root) as db:
        (newest,) = db.execute("SELECT max(at_utc) FROM journal").fetchone()
        db.execute("UPDATE journal SET at_utc = ?, payload = ? WHERE seq = 3", (newest, b"\xff"))
    _starts(root, monkeypatch)


# ---------------------------------------------------------------- BUG-75: plan steps


def _rerun_or_hold(run_root: Path, *, marked: bool) -> int:
    """A root whose restart planned the interrupted attempt's follow-up: a `rerun` with its
    dispatch step, or for a marked job a `hold` with its hold step. Answers the plan's seq."""
    text = _jil("j")
    [dispatch] = _open(run_root, text, ["j"], marked={"j": "posts"} if marked else None)
    _write(dispatch, "status.json", outcome="terminated", cause="parent lost", observed=_SIGTERMED)
    _restart(run_root, text)
    return _seq(run_root, "follow_up", event="plan")


def _step(**fields: Any) -> Callable[[Any], None]:
    """Change the plan's one step: its payload's or environment's fields, or its own."""

    def put(body: Any) -> None:
        step = body["steps"][0]
        for key, value in fields.items():
            if key in ("payload", "env"):
                step[key] |= value
            else:
                step[key] = value

    return put


def _add(**fields: Any) -> Callable[[Any], None]:
    """Give the plan's one step fields it does not have."""

    def put(body: Any) -> None:
        body["steps"][0].update(fields)

    return put


#: (case, marked, the damage, what the refusal names)
_STEPS: list[tuple[str, bool, Callable[[Any], None], str]] = [
    ("run-id", False, _step(attempt="freehand"), "replacement run id 'freehand'"),
    ("ordinal-one", False, _step(ordinal=1), "replacement ordinal 1"),
    ("ordinal-bool", False, _step(ordinal=True), "replacement ordinal True"),
    ("schedule", False, _step(env={"DSL41_SCHEDULED_AT": "x"}), "DSL41_SCHEDULED_AT 'x'"),
    ("schedule-gone", False, _step(env={"DSL41_SCHEDULED_AT": 5}), "lacks DSL41_SCHEDULED_AT"),
    ("after", False, _step(after=None), "replacement after None"),
    ("kind", False, _step(step="feed"), "this plan's one step is 'dispatch'"),
    ("payload-on-dispatch", False, _add(payload={}), "dispatch step fields"),
    ("hold-job", True, _step(payload={"job": "k"}), "hold step payload job 'k'"),
    ("hold-run", True, _step(payload={"run_number": 2}), "hold step payload run_number 2"),
    ("hold-flag", True, _step(payload={"hold": False}), "hold step payload hold False"),
    ("hold-status", True, _step(payload={"status": "SUCCESS"}), "a hold is FAILURE"),
    ("dispatch-on-hold", True, _add(ordinal=2), "hold step fields"),
    ("env-text", False, _step(env={"X": 5}), "replacement env holds a name or a value"),
    ("hold-payload-type", True, _add(payload=5), "hold step payload 5 is not an object"),
]


@pytest.mark.parametrize(
    ("marked", "damage", "named"), [case[1:] for case in _STEPS], ids=[c[0] for c in _STEPS]
)
def test_a_plan_step_that_does_not_read_refuses_the_restart_before_memory_changes(
    tmp_path: Path, marked: bool, damage: Callable[[Any], None], named: str
) -> None:
    """BUG-75: a plan step's kind, run id, ordinal and schedule, a hold or feed payload against
    its job and run, and dispatch fields on a dispatch alone, read at the restart's tail: the
    restart is refused naming the record's seq and the field, and writes nothing."""
    run_root = tmp_path / "run"
    seq = _rerun_or_hold(run_root, marked=marked)
    repair = _damage(run_root, "journal", seq, damage)
    before = rows(run_root)
    with pytest.raises(StoredStateRefused) as refused:
        asyncio.run(_resume(run_root, _jil("j")))
    assert f"journal record at seq {seq} (follow_up)" in str(refused.value)
    assert named in str(refused.value)
    assert rows(run_root) == before
    repair()
    _restart(run_root, _jil("j"))


# ---------------------------------------------------------------- the stored plan and its bytes


def test_the_plan_bytes_whose_hash_was_checked_are_the_bytes_decoded(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopping update's stored plan is read once: each part's bytes are read for the hash
    check and decoded from there (DL-432)."""
    from test_main_config_restart import estate_file, seed_root

    from dsl41.runner_update import open_plan

    path = estate_file(short_root)
    root = short_root / "run"
    _, plan = seed_root(path, stopping=True, boundary=False)
    reads: list[str] = []
    real = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        reads.append(self.name)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    opened = open_plan(root, plan.token)
    assert opened.estate.catalog.jobs
    assert sorted(reads) == sorted(set(reads))


def _mid_update(directory: Path, *, snapshot: bool = False) -> tuple[Path, Path, str]:
    """A main-config run root a live engine left mid-update: job A running (parked), an
    update that changes A admitted by the engine and STOPPING (its intent written by
    `EngineUpdate.admit`; the stop never comes), and with `snapshot` a snapshot taken then.
    Then the engine dies. Answers the config file, the root and the plan's token."""
    from test_main_config import JOB, estate_file

    from dsl41 import main_config as main
    from dsl41.reload_plan import reread
    from dsl41.runner_update import UpdateRequest

    path = estate_file(directory)
    initial = main.prepare(path)
    root = Path(main.load_host(path).run_root)

    async def seed() -> str:
        clock = RealClock()
        engine = start_run(
            initial.catalog,
            root,
            clock=clock,
            adapters={"CMD": FakeAdapter(default=None)},
            launched=main.profile_of(initial),
            source_capture=main.encoded_parts(initial),
        )
        engine.launch_settings = initial.metadata["launch"]
        try:
            engine.inject(Event(at=clock.now(), kind="FORCE_STARTJOB", payload={"job": "A"}))
            loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
            try:
                async with asyncio.timeout(10):
                    while "A" not in engine._live:
                        await asyncio.sleep(0.01)
            finally:
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
            (directory / "a.jil").write_text(JOB.replace("true", "echo captured"))
            result = reread(engine.update.live(), root / "plans", candidate=main.prepare(path))
            engine.update.stop_attempt = lambda job, cause: None  # type: ignore[method-assign]
            engine.update.admit(UpdateRequest(result.token, 1, engine.baseline_id, "mid"))
            assert engine.update.stopping
            if snapshot:
                engine.take_snapshot()
            return result.token
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    return path, root, asyncio.run(seed())


def _run_config(
    path: Path, monkeypatch: pytest.MonkeyPatch, *, serve: bool = False
) -> tuple[Any, list[str]]:
    """`dsl41 run --config` in process: its result, and the start-up scans and binds it began.
    With `serve`, it is stopped once it serves."""
    from dsl41.runner_stops import EngineStops

    began: list[str] = []
    real_scan, real_start = EngineStops.startup_scan, ControlServer.start

    async def scan(self: EngineStops) -> Any:
        began.append("scan")
        return await real_scan(self)

    async def start(self: ControlServer) -> None:
        began.append("bind")
        await real_start(self)

    monkeypatch.setattr(EngineStops, "startup_scan", scan)
    monkeypatch.setattr(ControlServer, "start", start)
    if serve:
        _stop_once_serving(monkeypatch)
    return CliRunner().invoke(app, ["run", "--config", str(path)]), began


def _intent(root: Path) -> int:
    return _seq(root, "config", event="intent")


#: (case, snapshot, table, the row, the damage, what the refusal names)
_STOPPING: list[tuple[str, bool, str, Callable[[Path], int], Callable[[Any], Any], str]] = [
    (
        "tail-run-number",
        False,
        "journal",
        _intent,
        lambda body: body["stop"][0].pop("run_number"),
        "config intent stop[0].run_number is None",
    ),
    (
        "tail-live-rev",
        False,
        "journal",
        _intent,
        lambda body: body.update(live_rev="bad"),
        "config intent live_rev is 'bad'",
    ),
    (
        "tail-filter",
        False,
        "journal",
        _intent,
        lambda body: body.update(filter="A"),
        "config intent filter is 'A'",
    ),
    (
        "snapshot-update",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: body.update(update=5),
        "update is int, not an object or null",
    ),
    (
        "snapshot-run-number",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: body["update"]["stop"][0].pop("run_number"),
        "config intent stop[0].run_number is None",
    ),
]


def _job(name: str) -> Callable[[Any], None]:
    """The intent's one stop entry names another job, its attempt kept."""

    def put(body: Any) -> None:
        intent = body.get("update", body)
        intent["stop"][0]["job"] = name

    return put


def _entry(**fields: Any) -> Callable[[Any], None]:
    """Change the intent's one stop entry's fields, in a tail intent or a snapshot's."""

    def put(body: Any) -> None:
        body.get("update", body)["stop"][0].update(fields)

    return put


_STOPPING += [
    (
        "tail-token",
        False,
        "journal",
        _intent,
        lambda body: body.update(token=5),
        "config intent token is 5, not text",
    ),
    (
        "tail-attempt",
        False,
        "journal",
        _intent,
        _entry(attempt="freehand"),
        "config intent stop[0].attempt 'freehand' is outside the ss11a uuid4 grammar",
    ),
    ("tail-cause", False, "journal", _intent, _entry(cause=5), "stop[0].cause is 5, not text"),
    (
        "tail-request",
        False,
        "journal",
        _intent,
        lambda body: body.update(request_id=5),
        "config intent request_id is 5, not text",
    ),
    (
        "snapshot-entry",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: body["update"]["stop"].__setitem__(0, 5),
        "config intent stop[0] is 5, not an object",
    ),
    (
        "snapshot-seq",
        True,
        "snapshots",
        _latest_snapshot,
        lambda body: body["update"].update(seq=0),
        "update seq is 0, not an integer from 1",
    ),
    ("tail-job", False, "journal", _intent, _job("B"), "stop[0].job 'B' is no job of"),
    ("snapshot-job", True, "snapshots", _latest_snapshot, _job("B"), "stop[0].job 'B' is no"),
    (
        "tail-run",
        False,
        "journal",
        _intent,
        lambda body: body["stop"][0].update(run_number=2),
        "stop[0] names A.2 with attempt",
    ),
    (
        "tail-stop-false",
        False,
        "journal",
        _intent,
        lambda body: body.update(stop=False),
        "config intent stop is False, not a list",
    ),
    (
        "tail-filter-false",
        False,
        "journal",
        _intent,
        lambda body: body.update(filter=False),
        "config intent filter is False",
    ),
    (
        "tail-no-attempt",
        False,
        "journal",
        _intent,
        lambda body: body["stop"][0].__delitem__("attempt"),
        "config intent stop[0] has no attempt",
    ),
]


@pytest.mark.parametrize(
    ("snapshot", "table", "key", "damage", "named"),
    [case[1:] for case in _STOPPING],
    ids=[case[0] for case in _STOPPING],
)
def test_an_update_in_stopping_that_does_not_read_refuses_the_start_before_anything(
    short_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_env: None,
    snapshot: bool,
    table: str,
    key: Callable[[Path], int],
    damage: Callable[[Any], Any],
    named: str,
) -> None:
    """A root an engine left mid-update, its intent in the tail or in a snapshot, one field
    damaged: `dsl41 run --config` refuses with exit 2 naming the record and the field, before
    any process scan or bind, the store and the lock note as they were. Repaired, it serves."""
    path, root, _ = _mid_update(short_root, snapshot=snapshot)
    found = key(root)
    repair = _damage(root, table, found, damage)
    before = _state(root)
    result, began = _run_config(path, monkeypatch)
    assert (result.exit_code, began) == (2, []), result.output
    # the record named: the snapshot's, or the intent's own when the fault is its job's
    seq = _intent(root) if "names A.2" in named or ".job 'B'" in named else found
    assert named in result.output and f"seq {seq}" in result.output
    assert _state(root) == before
    repair()
    result, began = _run_config(path, monkeypatch, serve=True)
    assert result.exit_code == 0, result.output
    assert "bind" in began


def test_a_changed_plan_part_refuses_the_resumed_update_by_its_file(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, cli_env: None
) -> None:
    """The stopping update's plan: a part whose bytes do not match the sha256 `plan.json`
    records refuses the restart, naming the token and the file, before any scan or bind."""
    path, root, token = _mid_update(short_root)
    plan_dir = root / "plans" / token
    name = json.loads((plan_dir / "plan.json").read_bytes())["parts"][0]["name"]
    part = plan_dir / name
    data = part.read_bytes()
    part.write_bytes(data + b"\n")
    before = _state(root)
    result, began = _run_config(path, monkeypatch)
    assert (result.exit_code, began) == (2, []), result.output
    assert token in result.output and "does not match the sha256 plan.json records" in result.output
    assert str(part) in result.output.replace("\n", "")
    assert _state(root) == before
    part.write_bytes(data)
    result, began = _run_config(path, monkeypatch, serve=True)
    assert result.exit_code == 0, result.output


def _applied_twice(directory: Path) -> tuple[Path, Path]:
    """A main-config root a live engine applied two updates in (revs 2 and 3), each with
    nothing to stop, so each applies in its admission (DL-560); no snapshot."""
    from test_main_config import JOB, estate_file

    from dsl41 import main_config as main
    from dsl41.reload_plan import reread
    from dsl41.runner_update import UpdateRequest

    path = estate_file(directory)
    initial = main.prepare(path)
    root = Path(main.load_host(path).run_root)

    async def seed() -> None:
        engine = start_run(
            initial.catalog,
            root,
            clock=RealClock(),
            adapters={"CMD": FakeAdapter(default=None)},
            launched=main.profile_of(initial),
            source_capture=main.encoded_parts(initial),
        )
        engine.launch_settings = initial.metadata["launch"]
        try:
            for n, command in ((2, "echo two"), (3, "echo three")):
                (directory / "a.jil").write_text(JOB.replace("true", command))
                result = reread(engine.update.live(), root / "plans", candidate=main.prepare(path))
                engine.update.admit(UpdateRequest(result.token, n - 1, engine.baseline_id, f"u{n}"))
                assert engine.config_rev == n
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    asyncio.run(seed())
    return path, root


@pytest.mark.parametrize("where", ["row", "seeded"])
def test_a_revision_the_tail_applies_is_read_before_the_engine(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, cli_env: None, where: str
) -> None:
    """Every configuration revision the tail applies is read and checked before the engine is
    built, not only the first and the active one: a middle revision whose bytes do not match
    their digest, or a `seeded` name its revision does not declare, refuses the start by name
    (DL-579). Repaired, the root serves."""
    path, root = _applied_twice(short_root)
    if where == "row":
        repair = _damage(root, "configs", 2, _profile)
        named = "configuration rev 2 does not match its recorded digest"
    else:
        seq = _seq(root, "config", event="applied", rev=2)
        repair = _damage(root, "journal", seq, lambda body: body.update(seeded=["NOPE"]))
        named = f"journal record at seq {seq} (config): ValueError: seeded 'NOPE'"
    before = _state(root)
    result, began = _run_config(path, monkeypatch)
    assert (result.exit_code, began) == (2, []), result.output
    assert named in result.output.replace("\n", "")
    assert _state(root) == before
    repair()
    result, began = _run_config(path, monkeypatch, serve=True)
    assert result.exit_code == 0, result.output


def test_a_configuration_row_that_reads_against_its_digest_is_checked_whole(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row whose digest was rewritten to match damaged bytes is read, and refused by its
    content, naming the rev."""
    root = short_root / "root"
    _written(root, snapshot=False)
    _damage(root, "configs", 1, _profile, digest=True)
    code, bound = _start(root, monkeypatch)
    err = capsys.readouterr().err
    assert (code, bound) == (2, []), err
    assert "configuration rev 1: unreadable configuration row" in err


# ---------------------------------------------------------------- held evidence and watches


def test_the_watch_lookback_reads_the_configuration_records_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookback from an open file watch's dispatch to the snapshot reads the store's
    `config` records alone, a chunk at a time, and keeps each watched job's last change: over a
    long range with one change and thousands of other records, none of the others is read, so
    an old unrelated record that does not decode cannot decide the start. A `config applied`
    record there that does not read is refused naming its seq (DL-566)."""
    from dsl41.runner_startup import _config_applied
    from dsl41.runner_config import Configuration

    catalog = lower_source(
        "insert_job: w\njob_type: f\nwatch_file: /tmp/x\nmachine: m\n\n"
        "insert_job: c\njob_type: c\ncommand: x\nmachine: m\n"
    )
    path = tmp_path / STORE_NAME
    identity = {"baseline_id": "b", "clock_domain": "virtual", "state_version": "1"}
    journal = Journal(SqliteStore(path, identity=identity), path=path)
    configuration = Configuration(catalog=catalog, profile=runtime_profile_from_cli())
    journal.append(_config_applied(1, configuration, journal, T0))
    attempt = "00000000-0000-4000-8000-000000000001"
    journal.append(
        dispatch_record(
            "w", 1, attempt=attempt, spool=None, started_at=T0, rev=1, first_dispatch_seq=2
        )
    )
    filler = [Record(T0, "preflight", None, None, {"items": []}) for _ in range(3000)]
    old = journal.append(*filler)
    applied = _config_applied(1, configuration, journal, T0 + timedelta(minutes=1))
    seq = journal.append(
        dataclasses.replace(applied, payload={**applied.payload, "changed": ["w", "c"]})
    )
    journal.append(*filler)
    later = journal.append(_config_applied(1, configuration, journal, T0 + timedelta(minutes=2)))
    journal.close()
    _damage(tmp_path, "journal", old, lambda body: b"\xff")  # unrelated, covered, unreadable
    with closing(SqliteStore(path, read_only=True)) as store:
        with pytest.raises(EngineError, match="journal suffix requires its snapshot's open table"):
            read_tail(store, old, where="engine.db")
        everything = read_tail(store, old, where="engine.db", open_table=_open_watch(store))
        tail = Tail([], [], everything.open, everything.position)

        def no_scan(self: SqliteStore, seq: int) -> Iterator[tuple[int, Record]]:
            raise AssertionError("the lookback reads no record but `config` ones")

        with monkeypatch.context() as patched:
            patched.setattr(SqliteStore, "read_from", no_scan)
            # the snapshot at the last record: only `w` is watched, its change kept
            assert _watch_changes(store, tail, later, catalog, "engine.db") == {"w": seq}
            # no snapshot: the tail holds every record, and the store is not read again
            assert _watch_changes(store, everything, 0, catalog, "engine.db") == {"w": seq}
    repair = _damage(tmp_path, "journal", seq, lambda body: body.update(changed=5))
    with closing(SqliteStore(path, read_only=True)) as store:
        with pytest.raises(StoredStateRefused, match=f"journal record at seq {seq} \\(config\\)"):
            _watch_changes(store, tail, later, catalog, "engine.db")
    repair()
    _damage(tmp_path, "journal", seq, lambda body: b"\xff")
    with closing(SqliteStore(path, read_only=True)) as store:
        with pytest.raises(StoredStateRefused, match=f"journal record at seq {seq}: "):
            _watch_changes(store, tail, later, catalog, "engine.db")


def _open_watch(store: SqliteStore) -> OpenTable:
    """The open table's watch attempt, read from its dispatch record (seq 2)."""
    table = OpenTable()
    for seq, record in store.read_kind("dispatch", 0, 2):
        table.note(seq, record)
    return table


def test_a_record_before_the_snapshot_that_a_start_reads_is_refused_by_name(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The start reads the store's first record (the configuration it opened with) even when a
    snapshot covers it: one that does not decode is refused by name, and the offline replay
    refuses it too."""
    root = short_root / "root"
    _written(root, snapshot=True)
    _damage(root, "journal", 1, lambda body: b"\xff")
    code, bound = _start(root, monkeypatch)
    err = capsys.readouterr().err
    assert (code, bound) == (2, []), err
    assert "unreadable store's first or newest record" in err and "seq 1" in err
    result = CliRunner().invoke(app, ["journal", str(root)])
    assert result.exit_code == 2 and "journal record at seq 1" in result.output


def test_a_newest_record_time_that_does_not_read_is_refused_by_its_seq_and_field(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The start reads the newest record's instant across the whole store, the snapshot's
    covered rows included: a stamp that is not a timestamp names its row and `at_utc`."""
    root = short_root / "root"
    _written(root, snapshot=True)
    with _db(root) as db:
        (at,) = db.execute("SELECT at_utc FROM journal WHERE seq = 3").fetchone()
        db.execute("UPDATE journal SET at_utc = 'zzzz' WHERE seq = 3")
    code, bound = _start(root, monkeypatch)
    err = capsys.readouterr().err
    assert (code, bound) == (2, []), err
    assert "the journal row at seq 3 does not decode" in err and "at_utc 'zzzz'" in err
    with _db(root) as db:
        db.execute("UPDATE journal SET at_utc = ? WHERE seq = 3", (at,))
    _starts(root, monkeypatch)


# ---------------------------------------------------------------- the readers that start nothing


@pytest.mark.parametrize("end", ["yesterday", 7, _NO_UTC], ids=["text", "number", "no-utc"])
def test_the_offline_readers_show_a_damaged_root_and_name_the_record(
    tmp_path: Path, cli_env: None, end: object
) -> None:
    """BUG-115's root, which the engine refuses: `dsl41 journal` prints the trace and `dsl41
    runs` the runs, exit 0, and each names the outcome it left out, its seq and field, in one
    warning line on standard error, whatever the stored end's type. A damaged plan that `runs`
    meets first is named the same way."""
    root = tmp_path / "root"
    _written(root, snapshot=False)
    outcome = _seq(root, "outcome", job="done")
    plan = _seq(root, "follow_up", event="plan", job="done")
    _damage(root, "journal", outcome, lambda body: body["status"].update(ended_at=end))
    _damage(root, "journal", plan, lambda body: body.update(plan="retry"))
    journal = CliRunner().invoke(app, ["journal", str(root)])
    assert journal.exit_code == 0, journal.output
    assert "STARTJOB" in journal.stdout and "done" in journal.stdout
    runs = CliRunner().invoke(app, ["runs", str(root)])
    assert runs.exit_code == 0, runs.output
    assert all(job in runs.stdout for job in ("done", "hold"))
    for result in (journal, runs):
        warnings = [line for line in result.stderr.splitlines() if line.startswith("warning:")]
        assert f"journal record at seq {outcome} (outcome)" in warnings[0]
        assert f"status.ended_at {end!r}" in warnings[0]
        assert f"journal record at seq {plan} (follow_up)" in warnings[1]
        assert "follow-up plan 'retry'" in warnings[1]
        assert len(warnings) == 2


@pytest.mark.parametrize("command", ["journal", "runs"])
def test_the_offline_readers_refuse_a_tail_row_that_does_not_decode(
    tmp_path: Path, cli_env: None, command: str
) -> None:
    """A row after the snapshot (here, every row) that does not decode: the replay cannot read
    past it, so both offline commands refuse by its seq, exit 2."""
    root = tmp_path / "root"
    _written(root, snapshot=False)
    seq = _seq(root, "outcome", job="done")
    _damage(root, "journal", seq, lambda body: b"\xff")
    result = CliRunner().invoke(app, [command, str(root)])
    assert result.exit_code == 2, result.output
    assert f"journal record at seq {seq}: UnreadableRecord" in result.output.replace("\n", "")


#: A job parked from its start, so its open attempt keeps the rows from its dispatch on
#: through a prune, and a job that completes after it.
_PRUNED_JIL = """insert_job: b
job_type: c
machine: localhost
command: x

insert_job: a
job_type: c
machine: localhost
command: x
"""


def _pruned(root: Path) -> None:
    """A run root a live engine pruned: `b` parked, `a` run to SUCCESS after it, two days on a
    snapshot under a one-day retention, whose prune step deletes the rows below `b`'s dispatch
    (the oldest open attempt). The rows from that dispatch to the snapshot are retained and
    covered by the snapshot, so the replay of `dsl41 runs` starts after them."""

    async def write() -> None:
        engine = start_run(
            lower_source(_PRUNED_JIL),
            root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(park={"b"})},
            settings=EngineSettings(retention_days=1),
        )
        for job in ("b", "a"):
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        await engine.clock.wait_until(T0 + timedelta(days=2))  # nothing is due meanwhile
        engine.take_snapshot()
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(write())
    [(first, _, _), *_] = rows(root)
    assert first == _seq(root, "dispatch", job="b") > 1  # the head is pruned


def _covered(root: Path, record_kind: str, **match: Any) -> int:
    """The seq of a retained row the snapshot covers."""
    seq = _seq(root, record_kind, **match)
    assert seq < _latest_snapshot(root)
    return seq


def test_runs_names_a_retained_covered_record_it_leaves_out(tmp_path: Path, cli_env: None) -> None:
    """On a pruned root `dsl41 runs` reads the retained rows the snapshot covers with each
    record's own check: a damaged plan there is left out and named, the rest shown, exit 0."""
    root = tmp_path / "root"
    _pruned(root)
    seq = _covered(root, "follow_up", event="plan", job="a")
    _damage(root, "journal", seq, lambda body: body.update(plan="retry"))
    result = CliRunner().invoke(app, ["runs", str(root)])
    assert result.exit_code == 0, result.output
    # a pruned root's own partial-history warning stands beside it
    warnings = [line for line in result.stderr.splitlines() if "journal record at seq" in line]
    assert len(warnings) == 1 and f"journal record at seq {seq} (follow_up)" in warnings[0]
    assert "follow-up plan 'retry'" in warnings[0]


@pytest.mark.parametrize("damage", ["input", "undecodable"])
def test_runs_refuses_a_retained_covered_record_it_needs(
    tmp_path: Path, cli_env: None, damage: str
) -> None:
    """On a pruned root, a retained covered input whose own check refuses it, or a retained
    row that does not decode: `dsl41 runs` refuses by its seq, exit 2."""
    root = tmp_path / "root"
    _pruned(root)
    seq = next(s for s, k, _ in rows(root) if k == "input")  # the first retained input
    assert seq < _latest_snapshot(root)
    if damage == "input":
        _damage(root, "journal", seq, lambda body: body.pop("index") and None)
        named = f"journal record at seq {seq} (input), at its check"
    else:
        _damage(root, "journal", seq, lambda body: b"\xff")
        named = f"journal record at seq {seq}: UnreadableRecord"
    result = CliRunner().invoke(app, ["runs", str(root)])
    assert result.exit_code == 2, result.output
    assert named in result.output.replace("\n", "")


@pytest.mark.parametrize("command", ["journal", "runs"])
def test_the_offline_readers_refuse_an_input_the_replay_needs(
    tmp_path: Path, cli_env: None, command: str
) -> None:
    root = tmp_path / "root"
    _written(root, snapshot=False)
    seq = _seq(root, "input", index=1)
    _damage(root, "journal", seq, lambda body: body.update(at="yesterday"))
    result = CliRunner().invoke(app, [command, str(root)])
    assert result.exit_code == 2, result.output
    assert f"journal record at seq {seq} (input)" in result.output
    assert "at 'yesterday' is not an ISO 8601 timestamp" in result.output


@pytest.mark.parametrize("end", ["yesterday", 7, True, ["x"], _NO_UTC])
def test_the_history_read_shows_an_unreadable_end_as_unknown(end: object) -> None:
    """A present end that does not read is unknown whatever its type, never the record's
    instant; an absent one is the completion's instant (DL-582)."""
    body = {"outcome": "natural", "status": {"exit_code": 0, "ended_at": end}}
    assert runner_runs._outcome(body | {"at": T0.isoformat()})["ended_at"] is None
    absent = {"outcome": "natural", "status": {"exit_code": 0}, "at": T0.isoformat()}
    assert runner_runs._outcome(absent)["ended_at"] == T0.isoformat()


def test_a_dispatch_start_time_with_no_utc_instant_is_refused_by_its_check() -> None:
    """A dispatch's `started_at` is converted to UTC by the history: one with no UTC instant
    is refused by the record's own check, naming the field, in every reader."""
    from dispatch_fixtures import dispatch_record as fixture

    attempt = "00000000-0000-4000-8000-000000000001"
    record = fixture("j", 1, attempt=attempt, spool=None, started_at=T0, rev=1)
    damaged = dataclasses.replace(record, payload={**record.payload, "started_at": _NO_UTC})
    check_record(record)
    with pytest.raises(EngineError) as refused:
        check_record(damaged)
    assert f"started_at '{_NO_UTC}' has no UTC instant" in str(refused.value)


def test_runs_takes_nothing_from_a_dispatch_it_leaves_out(
    tmp_path: Path, cli_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatch whose own check passes and whose position fold refuses it (a start time with
    a zone) is left out of `dsl41 runs` whole: no spool read and no attempt from it, one
    warning for its seq. A row the rest of the evidence gives on its own stays."""
    from dsl41 import runner_history

    root = tmp_path / "root"
    _written(root, snapshot=False)
    seq = _seq(root, "dispatch", job="hold")
    _damage(
        root, "journal", seq, lambda body: body.update(started_at=body["started_at"] + "+00:00")
    )
    read: list[str] = []
    real = runner_history.read_spool

    def spool(path: Path, job: str, run_number: int, run_id: str) -> Any:
        read.append(job)
        return real(path, job, run_number, run_id)

    monkeypatch.setattr(runner_history, "read_spool", spool)
    result = CliRunner().invoke(app, ["runs", str(root)])
    assert result.exit_code == 0, result.output
    warnings = [line for line in result.stderr.splitlines() if line.startswith("warning:")]
    assert len(warnings) == 1 and f"journal record at seq {seq} (dispatch)" in warnings[0]
    assert "hold" not in read and "done" in read
    # the other runs' rows stand on their own evidence
    assert "done" in result.stdout


def _applied_damage(root: Path, which: str) -> str:
    """Damage a root with two applied updates: a seeded name rev 2 does not declare, or the
    active rev's data stored as text. Answers what the refusal names."""
    if which == "seeded":
        seq = _seq(root, "config", event="applied", rev=2)
        _damage(root, "journal", seq, lambda body: body.update(seeded=["NOPE"]))
        return f"journal record at seq {seq} (config)"
    _damage(root, "configs", 3, lambda body: '{"x": 1}')
    return "configuration rev 3 data holds str"


@pytest.mark.parametrize("command", ["journal", "runs"])
@pytest.mark.parametrize("which", ["seeded", "text"])
def test_the_offline_readers_name_a_revision_fault_the_start_names(
    short_root: Path, cli_env: None, command: str, which: str
) -> None:
    """A seeded name its revision does not declare, or a configuration's data stored as text:
    both offline commands exit 2 and name the record and the field, as the start does."""
    _, root = _applied_twice(short_root)
    named = _applied_damage(root, which)
    result = CliRunner().invoke(app, [command, str(root)])
    assert result.exit_code == 2, result.output
    text = result.output.replace("\n", "")
    assert named in text
    assert ("seeded 'NOPE' is no global configuration rev 2" in text) is (which == "seeded")


def test_a_tail_read_names_the_record_that_does_not_decode() -> None:
    class Store:
        def read_from(self, seq: int) -> Iterator[tuple[int, Record]]:
            from dsl41.runner_store import UnreadableRecord

            raise UnreadableRecord(7, ValueError("bad"))
            yield  # pragma: no cover

    with pytest.raises(StoredStateRefused, match="journal record at seq 7: .*seq 7 does not"):
        read_tail(Store(), 0, where="engine.db")  # type: ignore[arg-type]


# ---------------------------------------------------------------- auxiliary data


def test_a_lock_note_that_is_not_utf8_names_no_holder(tmp_path: Path) -> None:
    """The lock holder's note feeds only another process's refusal text: bytes that do not
    decode read as "holder unknown", as a torn note does."""
    held = LeaderLock(tmp_path)
    held.acquire()
    try:
        (tmp_path / "leader.lock").write_bytes(b"\xff\xfe{")
        with pytest.raises(EngineError, match="holder unknown"):
            LeaderLock(tmp_path).acquire()
    finally:
        held.release()


def test_a_note_in_json_names_its_holder(tmp_path: Path) -> None:
    held = LeaderLock(tmp_path)
    held.acquire()
    try:
        (tmp_path / "leader.lock").write_text(json.dumps({"pid": 7, "host": "h", "since": "s"}))
        with pytest.raises(EngineError, match="pid 7 on h, since s"):
            LeaderLock(tmp_path).acquire()
    finally:
        held.release()
