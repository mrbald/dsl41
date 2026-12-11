"""A stopped state-29 run root is converted to state 30 at this release's ordinary start
(DL-601): the conversion is worked out once on the start's private copy, checked there with
every other start check, and written to the real store in one transaction at the start's
first write. Every row the root held stays; the journal state 29 wrote is never replayed.

The roots are built from `tests/fixtures/state29`, which the release that wrote state 29
wrote; no test runs its code. The virtual root starts through the start's own entry points on
a virtual clock; the real root starts through `dsl41 run` on the real clock. A start runs from
the root's parent folder, as the spool paths it recorded are relative to it.
"""

from __future__ import annotations

import asyncio
import copy
import shutil
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_cli_run import _stop_once_serving
from typer.testing import CliRunner

from dsl41 import runner_journal, runner_ledger, runner_startup, runner_store
from dsl41.canon import canonical_bytes, decode
from dsl41.cli import app
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter, FileWatcherAdapter
from dsl41.runner_admission import Envelope
from dsl41.runner_clock import EngineError, VirtualClock
from dsl41.runner_control import ControlServer
from dsl41.runner_cutover import (
    RESTART_REMEDY,
    RESTORE_REMEDY,
    SOURCE_STATE,
    TARGET_STATE,
    CutoverRefused,
    convert,
    cutover,
    read_cutover,
)
from dsl41.runner_journal import STORE_NAME, schedule_settlements
from dsl41.runner_ledger import STATE_MACHINE_VERSION, acquire_run_root
from dsl41.runner_startup import active_configuration, resume_run
from dsl41.runner_store import CUTOVER_SEQ, CUTOVER_STATE, Record, SqliteStore

FIXTURES = Path(__file__).parent / "fixtures" / "state29"

#: The virtual root: its clean stop, its last snapshot and the marker after it, which is the
#: last seq state 29 wrote. `tick_a` started at the stop's instant; `tick_b` is due at 08:40.
STOP = datetime(2026, 7, 1, 8, 20)
SNAPSHOT, CUT = 61, 62
#: This release's start on the virtual root: `tick_b`'s 08:40 fell due while it was stopped.
START = datetime(2026, 7, 1, 9)
#: The jobs of the virtual root's configuration, every one with a row.
JOBS = ("j", "k", "m", "tick_a", "tick_b", "v", "w")


def _root(kind: str, parent: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fixture root `kind` built under `parent`, which becomes the working folder: the
    store from its dump, and the folders git does not keep. Answers the root's relative path."""
    shutil.copytree(FIXTURES / kind, parent, dirs_exist_ok=True)
    run = parent / "run"
    dump = run / "engine.sql"
    with closing(sqlite3.connect(run / STORE_NAME)) as db:
        db.executescript(dump.read_text())
    dump.unlink()
    for name in ("runs", "plans"):
        (run / name).mkdir(exist_ok=True)
    monkeypatch.chdir(parent)
    return Path("run")


def _files(run: Path) -> dict[str, bytes | None]:
    """Every entry of the root with the bytes of each file."""
    return {
        str(entry.relative_to(run)): entry.read_bytes() if entry.is_file() else None
        for entry in sorted(run.rglob("*"))
    }


def _tables(run: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table of the root's store, in a fixed order."""
    with closing(sqlite3.connect(run / STORE_NAME)) as db:
        names = [
            str(row[0])
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return {
            name: sorted((tuple(row) for row in db.execute(f'SELECT * FROM "{name}"')), key=repr)
            for name in names
        }


def _meta(run: Path) -> dict[str, str]:
    with closing(sqlite3.connect(run / STORE_NAME)) as db:
        return {str(key): str(value) for key, value in db.execute("SELECT key, value FROM meta")}


def _execute(run: Path, statement: str, *params: Any) -> None:
    with closing(sqlite3.connect(run / STORE_NAME)) as db, db:
        db.execute(statement, params)


def _snapshot(run: Path, seq: int = SNAPSHOT) -> tuple[int, dict[str, Any]]:
    """The snapshots row at `seq`: its state version and its document."""
    with closing(sqlite3.connect(run / STORE_NAME)) as db:
        version, data = db.execute(
            "SELECT state_version, data FROM snapshots WHERE seq = ?", (seq,)
        ).fetchone()
    document = decode(data)
    assert isinstance(document, dict)
    return int(version), document


def _rewrite(run: Path, change: Callable[[dict[str, Any]], object]) -> None:
    """The last snapshot's document changed by `change`, written back canonical."""
    _, document = _snapshot(run)
    change(document)
    _execute(
        run, "UPDATE snapshots SET data = ? WHERE seq = ?", canonical_bytes(document), SNAPSHOT
    )


def _journal(run: Path, after: int = 0) -> list[tuple[int, str, Mapping[str, Any]]]:
    """The journal rows above `after`: seq, kind and payload."""
    with closing(SqliteStore(run / STORE_NAME, read_only=True)) as store:
        return [(seq, record.kind, record.payload) for seq, record in store.read_from(after)]


async def _resume(at: datetime = START, **options: Any) -> Engine:
    """This release's start on the virtual root with the configuration it stored, as `dsl41 run
    --config` makes it, on a virtual clock at `at`."""
    stored = active_configuration(Path("run"), locked=True)
    return await resume_run(
        stored.catalog,
        Path("run"),
        clock=VirtualClock(start=at),
        adapters={"CMD": FakeAdapter(default=None), "FW": FileWatcherAdapter()},
        declared=stored.profile,
        stored_sources=True,
        **options,
    )


async def _stopped(engine: Engine) -> None:
    await engine.shutdown()
    assert engine.journal is not None
    engine.journal.close()


async def _started(at: datetime = START, **options: Any) -> Engine:
    """`_resume`, and the loop run to quiescence at `at`."""
    engine = await _resume(at, **options)
    await engine.run_until_quiescent(at)
    return engine


@pytest.fixture
def virtual(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _root("virtual", tmp_path, monkeypatch)


# ---------------------------------------------------------------- the mapping


def _old(**position: Any) -> dict[str, Any]:
    """A state-29 document's parts the mapping reads, with two configured jobs and one
    retired row."""
    return {
        "state_version": 29,
        "config_rev": 3,
        "runs": {"a": [1]},
        "oracle": {"jobs": {"a": {"status": "SUCCESS"}, "b": {}, "gone": {"status": "INACTIVE"}}},
        "position": {"last_at": "2026-07-01T08:20:00", "frontier": "2026-07-01T08:20:00"}
        | position,
    }


def _schedule(boundary: str, inclusive: bool) -> dict[str, Any]:
    return {"boundary": boundary, "inclusive": inclusive, "pending": None, "halt": None}


@pytest.mark.parametrize(
    ("position", "inclusive"),
    [
        ({}, {"a": True, "b": True}),
        ({"ticks": None}, {"a": True, "b": True}),
        ({"ticks": []}, {"a": True, "b": True}),
        ({"ticks": [["a", "2026-07-01T08:20:00"]]}, {"a": False, "b": True}),
        ({"ticks": [["a", "2026-07-01T08:20:00+00:00"]]}, {"a": True, "b": True}),
        ({"ticks": [["a", "2026-07-01T08:20:00.000000"]]}, {"a": False, "b": True}),
        ({"ticks": [["a", "2026-07-01T08:19:00"]]}, {"a": True, "b": True}),
        ({"ticks": [["gone", "2026-07-01T08:20:00"]]}, {"a": True, "b": True}),
        (
            {"ticks": [["a", "2026-07-01T08:20:00"], ["b", "2026-07-01T08:20:00"]]},
            {"a": False, "b": False},
        ),
    ],
)
def test_the_mapping_starts_each_configured_job_at_the_frontier(
    position: dict[str, Any], inclusive: dict[str, bool]
) -> None:
    """each job of the configuration gets a schedule at the old frontier, inclusive unless
    the old ticks list the job at it; a retired row gets none; the frontier and the ticks go,
    `last_at` stays, and nothing else changes. The input is not changed (DL-601)."""
    old = _old(**position)
    before = copy.deepcopy(old)
    new = convert(old, ["a", "b"])
    assert old == before
    expected = copy.deepcopy(old)
    expected["state_version"] = 30
    expected["position"] = {"last_at": "2026-07-01T08:20:00"}
    expected["oracle"] |= {"schedule_seq": 0, "schedule_floor": None}
    for job in ("a", "b"):
        expected["oracle"]["jobs"][job]["schedule"] = _schedule(
            "2026-07-01T08:20:00", inclusive[job]
        )
    assert new == expected


def test_the_mapping_writes_the_frontier_as_state_30_writes_a_time() -> None:
    old = _old(frontier="2026-07-01T08:20:00.000000", ticks=[["a", "2026-07-01T08:20:00"]])
    new = convert(old, ["a"])
    assert new["oracle"]["jobs"]["a"]["schedule"] == _schedule("2026-07-01T08:20:00", False)
    assert TARGET_STATE == STATE_MACHINE_VERSION == SOURCE_STATE + 1


# ---------------------------------------------------------------- the precondition, unit


def _given(run: Path) -> dict[str, Any]:
    """What the virtual root's store gives `cutover`, unconverted."""
    with closing(SqliteStore(run / STORE_NAME, read_only=True)) as store:
        snapshot = store.latest_snapshot()
        assert snapshot is not None
        return {
            "meta": store.meta(),
            "seq": snapshot.seq,
            "state_version": snapshot.state_version,
            "data": snapshot.data,
            "last": list(store.read_from(snapshot.seq - 1)),
            "last_seq": store.last_seq(),
            "config_rev": store.current_config_rev(),
            "jobs": {job: "FW" if job in ("v", "w") else "CMD" for job in JOBS},
            "where": "root",
        }


def _document(given: dict[str, Any], change: Callable[[dict[str, Any]], object]) -> None:
    document = decode(given["data"])
    assert isinstance(document, dict)
    change(document)
    given["data"] = canonical_bytes(document)


def _set(path: str, value: object) -> Callable[[dict[str, Any]], None]:
    """A change that sets the dotted `path` of a document to `value`."""

    def change(document: dict[str, Any]) -> None:
        *parents, key = path.split(".")
        for part in parents:
            document = document[part]
        document[key] = value

    return change


def _drop(path: str) -> Callable[[dict[str, Any]], None]:
    def change(document: dict[str, Any]) -> None:
        *parents, key = path.split(".")
        for part in parents:
            document = document[part]
        del document[key]

    return change


_UNIT_CASES: dict[str, tuple[int, Callable[[dict[str, Any]], None]]] = {
    "meta label": (1, lambda given: given["meta"].update(state_version="30")),
    "row version": (1, lambda given: given.update(state_version=30)),
    "not canonical": (1, lambda given: given.update(data=b"{")),
    "not an object": (1, lambda given: given.update(data=canonical_bytes([29]))),
    "document version": (1, lambda given: _document(given, _set("state_version", 28))),
    "oracle": (1, lambda given: _document(given, _set("oracle", None))),
    "job rows": (1, lambda given: _document(given, _set("oracle.jobs", []))),
    "open": (1, lambda given: _document(given, _set("open", "x"))),
    "frontiers": (1, lambda given: _document(given, _set("frontiers", None))),
    "attempts": (1, lambda given: _document(given, _set("open.attempts", {}))),
    "a row that is not an object": (1, lambda given: _document(given, _set("oracle.jobs.m", 1))),
    "a row that does not read": (
        1,
        lambda given: _document(given, _set("oracle.jobs.m.status", "NOT_A_STATUS")),
    ),
    "no records": (2, lambda given: given.update(last=[])),
    "a record after the marker": (
        2,
        lambda given: given.update(
            last=[*given["last"], (CUT + 1, given["last"][0][1])], last_seq=CUT + 1
        ),
    ),
    "a marker of another snapshot": (
        2,
        lambda given: given.update(
            last=[
                given["last"][0],
                (CUT, Record(STOP, "engine", None, None, {"event": "snapshot", "seq": 45})),
            ]
        ),
    ),
    "an input before the marker": (
        2,
        lambda given: given.update(
            last=[(SNAPSHOT, Record(STOP, "input", None, None, {})), given["last"][1]]
        ),
    ),
    "unapplied": (3, lambda given: _document(given, _set("frontiers.applied_index", 17))),
    "older configuration": (4, lambda given: given.update(config_rev=1)),
    "open update": (5, lambda given: _document(given, _set("update", {"token": "t"}))),
    "no update field": (1, lambda given: _document(given, _drop("update"))),
    "a command's attempt": (6, lambda given: given["jobs"].update(w="CMD")),
    "an attempt that names no job": (6, lambda given: _document(given, _set("open.attempts", [1]))),
    "an attempt of no configured job": (6, lambda given: given["jobs"].pop("v")),
    "position": (7, lambda given: _document(given, _set("position", None))),
    "position key": (7, lambda given: _document(given, _set("position.queue", []))),
    "no frontier": (7, lambda given: _document(given, _drop("position.frontier"))),
    "frontier": (7, lambda given: _document(given, _set("position.frontier", "soon"))),
    "a frontier with an offset": (
        7,
        lambda given: _document(given, _set("position.frontier", "2026-07-01T08:20:00+00:00")),
    ),
    "a tick with an offset": (
        7,
        lambda given: _document(
            given, _set("position.ticks", [["tick_a", "2026-07-01T08:20:00+00:00"]])
        ),
    ),
    "ticks": (7, lambda given: _document(given, _set("position.ticks", "tick_a"))),
    "a tick": (7, lambda given: _document(given, _set("position.ticks", [["tick_a"]]))),
    "a tick's time": (7, lambda given: _document(given, _set("position.ticks", [["a", 1]]))),
    "missing row": (8, lambda given: _document(given, _drop("oracle.jobs.m"))),
    "schedule_seq": (9, lambda given: _document(given, _set("oracle.schedule_seq", 0))),
    "schedule_floor": (9, lambda given: _document(given, _set("oracle.schedule_floor", None))),
    "schedule": (9, lambda given: _document(given, _set("oracle.jobs.m.schedule", None))),
}


@pytest.mark.parametrize("case", sorted(_UNIT_CASES))
def test_each_precondition_item_is_checked_on_what_the_store_gives(
    virtual: Path, case: str
) -> None:
    """Each item, in each form the check reads, refused by number with its remedy: items 2 to 6
    by starting and stopping the root once with the release that wrote it, items 1 and 7 to 9
    by restoring a copy (DL-601)."""
    item, change = _UNIT_CASES[case]
    given = _given(virtual)
    assert cutover(**given).cut == CUT
    change(given)
    with pytest.raises(CutoverRefused) as refused:
        cutover(**given)
    assert refused.value.item == item
    remedy = RESTART_REMEDY if 2 <= item <= 6 else RESTORE_REMEDY
    message = str(refused.value)
    assert message.startswith(f"root: state 29 is not converted to 30: precondition {item} (")
    assert message.endswith(f". The root is unchanged. {remedy} (DL-601)")


_READ_CASES: dict[str, tuple[int, str]] = {
    "a snapshot row that does not read": (
        1,
        "UPDATE snapshots SET data = CAST(data AS TEXT) WHERE seq = 61",
    ),
    "a snapshot row label that does not read": (
        1,
        "UPDATE snapshots SET state_version = 'unknown' WHERE seq = 61",
    ),
    "no snapshot": (2, "DELETE FROM snapshots"),
    "a record that does not read": (2, "UPDATE journal SET payload = X'7B' WHERE seq = 62"),
    "a configuration that does not read": (1, "UPDATE configs SET data = X'7B7D' WHERE rev = 2"),
}


@pytest.mark.parametrize("case", sorted(_READ_CASES))
def test_a_store_that_does_not_read_is_refused_by_item(virtual: Path, case: str) -> None:
    """What the conversion reads from the store, refused by item when it does not read."""
    item, damage = _READ_CASES[case]
    _execute(virtual, damage)
    with closing(SqliteStore(virtual / STORE_NAME, read_only=True)) as store:
        with pytest.raises(CutoverRefused) as refused:
            read_cutover(store, where="root")
    assert refused.value.item == item


# ---------------------------------------------------------------- a conversion


def test_a_converted_snapshot_is_the_old_one_with_the_data_table_s_changes(
    virtual: Path,
) -> None:
    """the frontier and ticks go to each configured job's schedule; `tick_a` started at
    the frontier, so its schedule is exclusive there (DL-601)."""
    _, old = _snapshot(virtual)
    assert old["position"]["ticks"] == [["tick_a", "2026-07-01T08:20:00"]]
    asyncio.run(_start_and_stop())
    version, new = _snapshot(virtual)
    expected = copy.deepcopy(old)
    expected["state_version"] = 30
    expected["position"] = {"last_at": old["position"]["last_at"]}
    expected["oracle"] |= {"schedule_seq": 0, "schedule_floor": None}
    for job in JOBS:
        expected["oracle"]["jobs"][job]["schedule"] = _schedule(
            "2026-07-01T08:20:00", job != "tick_a"
        )
    assert (version, new) == (30, expected)


async def _start_and_stop(at: datetime = START) -> None:
    await _stopped(await _started(at))


def test_the_conversion_write_changes_only_the_delta_s_rows(
    virtual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """right after the write, `meta` has its new label and two new keys, the last
    snapshots row has its new version and bytes, and every other row of every table has the
    bytes it had, the older snapshots row included. The private copy is converted first; the
    real store once (DL-601)."""
    before = _tables(virtual)
    after: list[dict[str, list[tuple[Any, ...]]]] = []
    real = SqliteStore.cut_over
    paths: list[str] = []

    def cut_over(store: SqliteStore, given: Any) -> None:
        real(store, given)
        paths.append(str(store._path))
        if Path(store._path).resolve() == (virtual / STORE_NAME).resolve():
            after.append(_tables(virtual))

    monkeypatch.setattr(SqliteStore, "cut_over", cut_over)
    asyncio.run(_start_and_stop())
    assert len(paths) == 3 and len(after) == 1  # two inspections' copies, then the root
    changed = after[0]
    old_meta = dict(before.pop("meta"))
    assert dict(changed.pop("meta")) == old_meta | {
        "state_version": "30",
        CUTOVER_SEQ: str(CUT),
        CUTOVER_STATE: "29",
    }
    old_rows, new_rows = before.pop("snapshots"), changed.pop("snapshots")
    assert [row[:3] for row in old_rows] == [(45, STOP_STAMP, 29), (SNAPSHOT, STOP_STAMP, 29)]
    assert new_rows[0] == old_rows[0]
    assert new_rows[1][:3] == (SNAPSHOT, STOP_STAMP, 30) and new_rows[1][3] != old_rows[1][3]
    assert changed == before


STOP_STAMP = "2026-07-01T08:20:00.000000"


def test_a_start_reads_the_converted_copy_and_writes_after_every_check(
    virtual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the configuration read and the start's own inspection each convert their
    private copy and leave the root as it was; the real store is converted by the start's
    first write, from what its inspection worked out, and derives nothing again (DL-601)."""
    files = _files(virtual)
    stored = active_configuration(virtual, locked=True)
    assert sorted(stored.catalog.jobs) == list(JOBS)
    assert _files(virtual) == files
    reads: list[int] = []
    real = runner_startup.read_cutover

    def counted(store: Any, *, where: str) -> Any:
        reads.append(1)
        return real(store, where=where)

    monkeypatch.setattr(runner_startup, "read_cutover", counted)
    asyncio.run(_start_and_stop())
    assert len(reads) == 2  # the configuration read's copy and the start's
    assert _meta(virtual)["state_version"] == "30"


def test_a_converted_root_starts_and_runs_where_29_stopped(virtual: Path) -> None:
    """on the virtual root: the start reaches RUNNING; the journal state 29 wrote stays,
    every row of it; the first record this release writes follows the cut (DL-601)."""
    old = _journal(virtual)

    async def scenario() -> None:
        engine = await _started()
        assert engine.lifecycle.state == "RUNNING"
        await _stopped(engine)

    asyncio.run(scenario())
    journal = _journal(virtual)
    assert journal[: len(old)] == old and journal[len(old)][0] == CUT + 1
    events = [payload["event"] for _, kind, payload in journal[len(old) :] if kind == "engine"]
    assert events[0] == "started"


# ---------------------------------------------------------------- refusals


def _killed(run: Path) -> None:
    """The root as a stop that never finished leaves it: no snapshot at the stop, so the last
    one is followed by the records after it."""
    _execute(run, "DELETE FROM snapshots WHERE seq = ?", SNAPSHOT)


def _appended(run: Path) -> None:
    _execute(
        run,
        "INSERT INTO journal(at_utc, kind, actor, request_id, payload)"
        " SELECT at_utc, kind, actor, request_id, payload FROM journal WHERE seq = ?",
        SNAPSHOT,
    )


def _command_attempt(document: dict[str, Any]) -> None:
    attempts = document["open"]["attempts"]
    assert sorted(attempt["job"] for attempt in attempts) == ["v", "w"]
    attempts[0]["job"] = "m"


_START_CASES: dict[str, tuple[int, Callable[[Path], object]]] = {
    "row version": (1, lambda run: _execute(run, "UPDATE snapshots SET state_version = 30")),
    "document version": (1, lambda run: _rewrite(run, _set("state_version", 28))),
    "row label": (
        1,
        lambda run: _execute(
            run, "UPDATE snapshots SET state_version = 'unknown' WHERE seq = ?", SNAPSHOT
        ),
    ),
    "no update field": (1, lambda run: _rewrite(run, _drop("update"))),
    "killed": (2, _killed),
    "a record after the marker": (2, _appended),
    "unapplied": (3, lambda run: _rewrite(run, _set("frontiers.applied_index", 17))),
    "older configuration": (4, lambda run: _rewrite(run, _set("config_rev", 1))),
    "open update": (5, lambda run: _rewrite(run, _set("update", {"token": "t"}))),
    "a command's attempt": (6, lambda run: _rewrite(run, _command_attempt)),
    "frontier": (7, lambda run: _rewrite(run, _set("position.frontier", "soon"))),
    "a frontier with an offset": (
        7,
        lambda run: _rewrite(run, _set("position.frontier", "2026-07-01T08:20:00+00:00")),
    ),
    "missing row": (8, lambda run: _rewrite(run, _drop("oracle.jobs.m"))),
    "schedule": (9, lambda run: _rewrite(run, _set("oracle.jobs.m.schedule", None))),
}


@pytest.mark.parametrize("case", sorted(_START_CASES))
def test_a_root_that_fails_an_item_is_refused_unchanged(virtual: Path, case: str) -> None:
    """the configuration read and the start each refuse the root by item, with its
    remedy, before anything is written: every file of the root keeps its bytes (DL-601)."""
    item, damage = _START_CASES[case]
    catalog = active_configuration(virtual, locked=True).catalog
    damage(virtual)
    files = _files(virtual)
    remedy = RESTART_REMEDY if 2 <= item <= 6 else RESTORE_REMEDY
    with pytest.raises(CutoverRefused) as read:
        active_configuration(virtual, locked=True)

    async def start() -> None:
        await resume_run(
            catalog,
            virtual,
            clock=VirtualClock(start=START),
            adapters={"CMD": FakeAdapter(default=None), "FW": FileWatcherAdapter()},
        )

    with pytest.raises(CutoverRefused) as started:
        asyncio.run(start())
    for refused in (read.value, started.value):
        assert refused.item == item
        assert str(refused).startswith(
            f"{virtual / STORE_NAME}: state 29 is not converted to 30: precondition {item} ("
        )
        assert str(refused).endswith(f". The root is unchanged. {remedy} (DL-601)")
    assert _files(virtual) == files


@pytest.mark.parametrize("label", ["28", "31", None])
def test_a_root_at_another_state_is_refused_as_before(virtual: Path, label: str | None) -> None:
    """only the label 29 selects the conversion; any other label, or none, is refused by
    the state-version check, root unchanged (DL-601)."""
    if label is None:
        _execute(virtual, "DELETE FROM meta WHERE key = 'state_version'")
    else:
        _execute(virtual, "UPDATE meta SET value = ? WHERE key = 'state_version'", label)
    files = _files(virtual)
    with pytest.raises(EngineError) as refused:
        asyncio.run(_resume())
    assert not isinstance(refused.value, CutoverRefused)
    assert str(refused.value) == (
        f"{virtual / STORE_NAME}: state version {label}, this binary runs 30: cannot resume; root"
        " unchanged. Run the release that wrote it, or start a fresh run root. Drain and"
        " snapshot do not convert state (DL-424)"
    )
    assert _files(virtual) == files


def test_a_busy_lock_refuses_a_state_29_root_unchanged(
    virtual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """another holder of the lock refuses the start before it reads the store (DL-601)."""
    monkeypatch.setattr(runner_ledger, "ACQUIRE_PATIENCE_S", 0.0)
    catalog = active_configuration(virtual, locked=True).catalog
    holder = acquire_run_root(virtual)
    try:
        files = _files(virtual)

        async def start() -> None:
            await resume_run(
                catalog,
                virtual,
                clock=VirtualClock(start=START),
                adapters={"CMD": FakeAdapter(default=None), "FW": FileWatcherAdapter()},
            )

        with pytest.raises(EngineError, match="is held by another engine"):
            asyncio.run(start())
        assert _files(virtual) == files
    finally:
        holder.release()
    assert _meta(virtual)["state_version"] == "29"


def test_a_store_changed_after_its_inspection_is_not_converted(
    virtual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the write first checks that the real store still holds the snapshot and the last
    seq the conversion read; a store changed since is refused by name and nothing is
    converted (DL-601)."""
    real = SqliteStore.cut_over
    root = (virtual / STORE_NAME).resolve()

    def changed_first(store: SqliteStore, given: Any) -> None:
        if Path(store._path).resolve() == root:
            _appended(virtual)
        real(store, given)

    monkeypatch.setattr(SqliteStore, "cut_over", changed_first)
    with pytest.raises(EngineError) as refused:
        asyncio.run(_resume())
    assert str(refused.value) == (
        f"{virtual / STORE_NAME} changed after it was inspected: not converted from state 29"
    )
    assert _meta(virtual)["state_version"] == "29"
    assert _snapshot(virtual)[0] == 29


# ---------------------------------------------------------------- a fault in the write


def test_a_fault_inside_the_conversion_write_leaves_state_29(
    virtual: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the write's COMMIT fails on the real store; the transaction rolls back, every row
    is as it was, and the next start converts and runs (DL-601)."""
    before = _tables(virtual)
    root = (virtual / STORE_NAME).resolve()
    real = runner_store._commit

    def failing(db: sqlite3.Connection) -> None:
        (_, _, path), *_ = db.execute("PRAGMA database_list").fetchall()
        cutting = db.execute("SELECT 1 FROM meta WHERE key = ?", (CUTOVER_SEQ,)).fetchone()
        if Path(path).resolve() == root and cutting is not None:
            runner_store._end(db, "ROLLBACK")
            raise sqlite3.OperationalError("database or disk is full")
        real(db)

    with monkeypatch.context() as patched:
        patched.setattr(runner_store, "_commit", failing)
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            asyncio.run(_resume())
    assert _tables(virtual) == before

    async def scenario() -> None:
        engine = await _started()
        assert engine.lifecycle.state == "RUNNING"
        await _stopped(engine)

    asyncio.run(scenario())
    assert _meta(virtual)["state_version"] == "30"


# ---------------------------------------------------------------- the real root


RUN = ["run", "estate.jil", "--run-root", "run", "--as-machine", "fixture-host"]


@pytest.mark.usefixtures("cli_env")
def test_a_state_29_root_starts_with_the_ordinary_run_command(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """on the real clock: the command the root was started with starts it again, converted,
    and stops it as SIGTERM does once it ran (DL-601)."""
    run = _root("real", short_root, monkeypatch)
    _stop_once_serving(monkeypatch)
    result = CliRunner().invoke(app, RUN)
    assert result.exit_code == 0, result.output
    meta = _meta(run)
    assert (meta["state_version"], meta[CUTOVER_SEQ], meta[CUTOVER_STATE]) == ("30", "5", "29")
    after = _journal(run, after=5)
    assert after[0][0] == 6
    assert [payload["event"] for _, kind, payload in after if kind == "engine"][0] == "started"


@pytest.mark.usefixtures("cli_env")
def test_a_converting_start_logs_its_lifecycle_once_each_in_order(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the run's lines on its two streams as a terminal shows them: the start, the conversion
    after it commits, `engine up`, the running state, the stop request and the last line
    (DL-602)."""
    from lifecycle_lines import LIFECYCLE_PREFIXES

    from dsl41.ir import tool_version

    _root("real", short_root, monkeypatch)
    _stop_once_serving(monkeypatch)
    result = CliRunner().invoke(app, RUN)
    assert result.exit_code == 0, result.output
    kept = LIFECYCLE_PREFIXES + ("engine up; control socket: ", "engine stopped: ")
    lines = [line for line in result.output.splitlines() if line.startswith(kept)]
    assert lines == [
        f"dsl41: engine starting: version {tool_version()}, run root run",
        "dsl41: run root converted from state 29 to state 30; the cut is seq 5 (DL-601)",
        f"engine up; control socket: {lines[2].removeprefix('engine up; control socket: ')}",
        "dsl41: engine running: state 30, catalog revision 1, 1 jobs, restart",
        "dsl41: stop requested: STOPPED",
        "engine stopped: clean_shutdown",
    ]
    assert lines[2].endswith("control.sock")


@pytest.mark.usefixtures("cli_env")
def test_a_start_that_fails_after_the_conversion_leaves_a_state_30_root(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the control socket does not bind after the write; the root is state 30, and the
    next ordinary start resumes it without converting it again (DL-601)."""
    run = _root("real", short_root, monkeypatch)
    with monkeypatch.context() as patched:

        async def unbound(self: ControlServer) -> None:
            raise EngineError("test: the bind fails")

        patched.setattr(ControlServer, "start", unbound)
        failed = CliRunner().invoke(app, RUN)
    assert failed.exit_code != 0 and "test: the bind fails" in failed.output
    meta = _meta(run)
    assert (meta["state_version"], meta[CUTOVER_SEQ], meta[CUTOVER_STATE]) == ("30", "5", "29")
    converted = _snapshot(run, 4)

    def never(*args: Any) -> None:
        raise AssertionError("a state-30 root is converted again")

    monkeypatch.setattr(SqliteStore, "cut_over", never)
    _stop_once_serving(monkeypatch)
    again = CliRunner().invoke(app, RUN)
    assert again.exit_code == 0, again.output
    assert _meta(run) == meta and _snapshot(run, 4) == converted


@pytest.mark.usefixtures("cli_env")
def test_a_launch_estate_that_differs_refuses_a_state_29_root_unchanged(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """the start's launch checks run on the converted copy and refuse before the write (DL-601)."""
    run = _root("real", short_root, monkeypatch)
    Path("estate.jil").write_text("insert_job: idle\njob_type: c\ncommand: false\n")
    files = _files(run)
    result = CliRunner().invoke(app, RUN)
    assert result.exit_code != 0 and "catalog hash mismatch" in result.output
    assert _files(run) == files
    # the converted copy commits nothing, so the start logs no conversion (DL-602)
    assert "dsl41: run root converted" not in result.output


# ---------------------------------------------------------------- a state-30 root


def test_a_state_30_root_starts_as_it_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """a root this release wrote is never converted: its start reads and writes what it did
    with the conversion's selection taken out, `meta` gains no key (DL-601), and it logs no
    conversion (DL-602)."""
    from genesis_harness import _close as _closed
    from genesis_harness import _genesis
    from genesis_harness import _resume as _resumed

    _closed(_genesis(tmp_path / "with"))
    shutil.copytree(tmp_path / "with", tmp_path / "without")
    meta = _meta(tmp_path / "with")
    assert CUTOVER_SEQ not in meta and meta["state_version"] == "30"

    def never(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a state-30 root is converted")

    with monkeypatch.context() as patched:
        patched.setattr(runner_startup, "read_cutover", never)
        patched.setattr(SqliteStore, "cut_over", never)
        _closed(_resumed(tmp_path / "with", text=_C1))
    with monkeypatch.context() as patched:
        patched.setattr(runner_startup, "SOURCE_STATE", -1)
        _closed(_resumed(tmp_path / "without", text=_C1))
    assert _meta(tmp_path / "with") == _meta(tmp_path / "without") == meta
    assert [(seq, kind) for seq, kind, _ in _journal(tmp_path / "with")] == [
        (seq, kind) for seq, kind, _ in _journal(tmp_path / "without")
    ]
    assert "dsl41: run root converted" not in capsys.readouterr().err


_C1 = "insert_job: a\njob_type: c\ncommand: x\n\ninsert_job: b\njob_type: c\ncommand: y\n"


# ---------------------------------------------------------------- slots across the cut


def _settled(run: Path, job: str | None = None) -> list[dict[str, Any]]:
    with closing(SqliteStore(run / STORE_NAME, read_only=True)) as store:
        return schedule_settlements(store, job=job)


def _downtime(job: str, at: str) -> dict[str, Any]:
    return {"count": 1, "first": at, "job": job, "last": at, "reason": "downtime"}


def _starts(run: Path, job: str) -> list[int]:
    """The seqs of the start inputs of `job` this release wrote."""
    return [
        seq
        for seq, kind, payload in _journal(run, after=CUT)
        if kind == "input" and payload.get("payload", {}).get("job") == job
    ]


def test_a_slot_29_decided_is_not_counted_again_and_one_missed_is_settled(
    virtual: Path,
) -> None:
    """`tick_a` started at the frontier under 29, so its 08:20 slot is neither started nor
    settled again; `tick_b`'s 08:40 fell due while stopped and is settled as downtime at the
    first RESUME; a job with no schedule gets nothing (DL-601)."""
    assert _settled(virtual) == []
    asyncio.run(_start_and_stop())
    assert _settled(virtual) == [_downtime("tick_b", "2026-07-01T08:40:00")]
    assert _starts(virtual, "tick_a") == _starts(virtual, "tick_b") == []
    resume = [payload for _, kind, payload in _journal(virtual, after=CUT) if kind == "input"]
    assert [payload["schedule"]["action"] for payload in resume] == ["resume"]


def test_a_slot_at_the_frontier_29_did_not_decide_is_counted(virtual: Path) -> None:
    """had the old ticks not held `tick_a` at the frontier, its 08:20 slot is counted (DL-601)."""
    _rewrite(virtual, _set("position.ticks", []))
    asyncio.run(_start_and_stop())
    assert _settled(virtual) == [
        _downtime("tick_a", "2026-07-01T08:20:00"),
        _downtime("tick_b", "2026-07-01T08:40:00"),
    ]


def test_a_job_live_at_the_stop_settles_its_missed_slot_at_its_exit(virtual: Path) -> None:
    """`w` is live across the stop; its slot of the next day is not settled at RESUME but
    at its exit, as busy; `tick_a`'s next day's slot, missed while stopped, as downtime (DL-601)."""
    at = datetime(2026, 7, 2, 8, 30)

    async def scenario() -> None:
        engine = await _started(at)
        assert _settled(virtual, "w") == []
        killed = engine.submit(
            Event(at=at, kind="KILLJOB", payload={"job": "w"}),
            Envelope(
                request_id="kill-w",
                expect={"job:w": engine.oracle.store.revision("job:w")},
                claimed_actor="operator",
            ),
        )
        await engine.run_until_quiescent(at)
        assert (await killed).decision == "applied"
        await _stopped(engine)

    asyncio.run(scenario())
    assert _settled(virtual) == [
        _downtime("tick_a", "2026-07-02T08:20:00"),
        _downtime("tick_b", "2026-07-01T08:40:00"),
        {
            "count": 1,
            "first": "2026-07-02T08:15:00",
            "job": "w",
            "last": "2026-07-02T08:15:00",
            "reason": "busy",
        },
    ]


# ---------------------------------------------------------------- after the cut


@pytest.mark.usefixtures("cli_env")
def test_the_offline_readers_read_a_converted_root_from_its_snapshot(virtual: Path) -> None:
    """`dsl41 runs` and `dsl41 journal` read a converted root as a pruned one: from its
    latest snapshot, never replaying the retained rows 29 wrote, which under state 30 would
    replay differently (the OFF_HOLD that started `m`, the slot `tick_b` missed) (DL-601)."""
    asyncio.run(_start_and_stop())
    _, document = _snapshot(virtual)
    runs = CliRunner().invoke(app, ["runs", "run"])
    assert runs.exit_code == 0, runs.output
    listed = [line.split()[:2] for line in runs.output.splitlines()[2:] if line.strip()]
    assert listed == [
        [job, str(row["run"])] for job in sorted(document["runs"]) for row in document["runs"][job]
    ]
    journal = CliRunner().invoke(app, ["journal", "run"])
    assert journal.exit_code == 0, journal.output
    assert journal.output.startswith("trace since the snapshot at 2026-07-01T08:20:00;")
    # the anchor is what keeps them from the rows 29 wrote
    _execute(virtual, "DELETE FROM meta WHERE key = ?", CUTOVER_SEQ)
    for verb in ("runs", "journal"):
        replayed = CliRunner().invoke(app, [verb, "run"])
        assert replayed.exit_code != 0 and "replay diverged" in replayed.output


_UNCOVERED = {
    "no snapshot": "DELETE FROM snapshots",
    "no snapshot and no journal row": "DELETE FROM snapshots; DELETE FROM journal",
    "a snapshot below the cut": (
        f"DELETE FROM snapshots WHERE seq <> {SNAPSHOT};"
        f" UPDATE snapshots SET seq = {SNAPSHOT - 1} WHERE seq = {SNAPSHOT}"
    ),
}


@pytest.mark.parametrize("case", sorted(_UNCOVERED))
@pytest.mark.usefixtures("cli_env")
def test_a_converted_root_whose_snapshot_does_not_cover_its_cut_is_refused_before_a_fold(
    virtual: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """a converted root that keeps seq 1, or no journal row at all, but whose latest
    snapshot is missing, or lies below the snapshot its conversion wrote, is refused by the
    start's configuration read, by the start and by `dsl41 runs` and `dsl41 journal`, before
    any of them folds a record (DL-601)."""
    asyncio.run(_start_and_stop())
    catalog = active_configuration(virtual, locked=True).catalog
    assert _journal(virtual)[0][0] == 1
    with closing(sqlite3.connect(virtual / STORE_NAME)) as db, db:
        db.executescript(_UNCOVERED[case])
    tables = _tables(virtual)

    def folded(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a record is folded")

    monkeypatch.setattr(runner_startup, "read_tail", folded)
    monkeypatch.setattr(runner_journal, "read_offline", folded)
    expected = (
        f"{virtual / STORE_NAME}: the store's snapshot does not cover its cut at seq {CUT}, and"
        " the records at or below the cut are never replayed. Restore a known-good copy of the"
        " root (DL-601)"
    )
    with pytest.raises(EngineError) as read:
        active_configuration(virtual, locked=True)

    async def start() -> None:
        await resume_run(
            catalog,
            virtual,
            clock=VirtualClock(start=START),
            adapters={"CMD": FakeAdapter(default=None), "FW": FileWatcherAdapter()},
        )

    with pytest.raises(EngineError) as started:
        asyncio.run(start())
    assert str(read.value) == str(started.value) == expected
    for verb in ("runs", "journal"):
        refused = CliRunner().invoke(app, [verb, "run"])
        assert refused.exit_code != 0
        assert f"the store's snapshot does not cover its cut at seq {CUT}" in refused.output
    assert _tables(virtual) == tables


def test_a_converted_root_with_no_journal_row_replays_under_its_snapshots_configuration(
    virtual: Path,
) -> None:
    """a converted root whose journal rows are gone but whose covering snapshot is kept
    replays under the snapshot's configuration, not under the reader's fallback (DL-601)."""
    asyncio.run(_start_and_stop())
    stored = active_configuration(virtual, locked=True)
    with closing(sqlite3.connect(virtual / STORE_NAME)) as db, db:
        db.execute("DELETE FROM journal")
    fallback = stored.model_copy(update={"catalog": stored.catalog.model_copy(update={"jobs": {}})})
    with closing(SqliteStore(virtual / STORE_NAME, read_only=True)) as store:
        replayed = runner_journal.replay_store(store, where="store", fallback=fallback)
    assert replayed.anchor is not None
    assert replayed.anchor.seq == SNAPSHOT
    assert replayed.oracle.catalog == stored.catalog


def test_a_converted_root_keeps_its_history_its_decisions_and_its_watches(virtual: Path) -> None:
    """`history` shows `m`'s run from before the cut; an exact retry of `hold-m` returns
    the decision 29 recorded and writes nothing; the watch `v` open at the stop is taken up,
    not dispatched again; the `config applied` after `w`'s dispatch counts as a change, so
    `w` is stopped and run again (DL-601)."""
    _, old = _snapshot(virtual)
    (watch,) = [entry for entry in old["open"]["attempts"] if entry["job"] == "v"]

    async def scenario() -> None:
        engine = await _started()
        server = ControlServer(engine, virtual / "control.sock")
        history = await server._respond({"cmd": "history", "job": "m"})
        (run,) = history["runs"]
        assert (run["row"]["run_number"], run["row"]["status"]) == (1, "SUCCESS")
        assert run["row"]["started_at"] == "2026-07-01T08:06:00"
        written = len(_journal(virtual))
        retried = engine.submit(
            Event(at=START, kind="ON_HOLD", payload={"job": "m"}),
            Envelope(request_id="hold-m", expect={"job:m": 0}, claimed_actor="operator"),
        )
        await engine.run_until_quiescent(START)
        decided = await retried
        assert (decided.index, decided.decision, decided.revisions) == (1, "applied", {"job:m": 1})
        assert len(_journal(virtual)) == written
        watched = await server._respond({"cmd": "history", "job": "v"})
        (attempt,) = watched["runs"][0]["attempts"]
        assert attempt["attempt"] == watch["attempt"] and attempt["outcome"] is None
        await _stopped(engine)

    asyncio.run(scenario())
    after = _journal(virtual, after=CUT)
    assert [payload["job"] for _, kind, payload in after if kind == "dispatch"] == ["w", "j", "k"]
    (stopped,) = [payload for _, kind, payload in after if kind == "outcome"]
    assert (stopped["job"], stopped["cause"]) == ("w", "update_stop")
