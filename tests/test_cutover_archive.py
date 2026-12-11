"""The archive of a run root converted from state 29 (DL-601). The worker steps a file of the
layout before to this one at its open, and records the root's cut in the transaction of its
first copy, so the records state 29 wrote keep reading as state 29. A file it cannot read that
way stops it, writing nothing.

The archives are written by this release's own archive code from the unconverted fixture
store, then stepped down to the layout before: the layout before is this one without
`archive_cutovers` and `record_state`."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_archive import (
    _archive,
    _armed,
    _closed_after,  # noqa: F401 -- its teardown stops each worker this module arms
    _drain,
    _later,
    _round,
    _rows,
    _run,
    _settings,
    _store,
)
from test_cutover import CUT, STOP, _meta, _resume, _root

from dsl41 import runner_archive
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_admission import Envelope
from dsl41.runner_archive import ARCHIVE_LAYOUT, PREVIOUS_LAYOUT, Archive
from dsl41.runner_journal import STORE_NAME
from dsl41.runner_store import SqliteStore

#: Two days after the stop: the rows state 29 wrote are past the one day the journal keeps.
AT = datetime(2026, 7, 3, 9)
OTHER = "0" * 32


@pytest.fixture
def virtual(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return _root("virtual", tmp_path, monkeypatch)


def _held(run: Path, first: int, below: int, *, root_id: str | None = None) -> None:
    """The root's archive holding the unconverted store's rows from `first` to below `below`,
    under `root_id` when given, in the layout before."""
    meta = _meta(run) | ({} if root_id is None else {"root_id": root_id})
    with closing(SqliteStore(run / STORE_NAME, read_only=True)) as store:
        archive = Archive(run / "archive.db", meta, lambda: STOP)
        try:
            image = runner_archive._image(
                store.raw_batch(first, below, below - first), archive.meta, "2026-07-01T08:30:00"
            )
            archive.take(image)
            archive.check(image)
        finally:
            archive.close()
    with closing(sqlite3.connect(run / "archive.db")) as db, db:
        db.execute("DROP VIEW record_state")
        db.execute("DROP TABLE archive_cutovers")
        db.execute("UPDATE meta SET value = ? WHERE key = 'layout'", (PREVIOUS_LAYOUT,))


def _records(run: Path) -> list[tuple[Any, ...]]:
    with closing(_archive(run)) as db:
        return _rows(db, "SELECT * FROM records ORDER BY root_id, seq")


async def _upgraded(rounds: int = 2) -> Engine:
    """This release's start on the root with an archive. The attempts open at the stop are
    killed, so no open attempt holds the rounds' bound; each round is two days after the one
    before, so the next copies and prunes what this release wrote before it."""
    settings = _settings()
    engine = _armed(await _resume(AT, settings=settings), Path("run"), settings)
    await engine.run_until_quiescent(AT)
    for job in ("j", "k", "v", "w"):
        killed = engine.submit(
            Event(at=AT, kind="KILLJOB", payload={"job": job}),
            Envelope(
                request_id=f"kill-{job}",
                expect={f"job:{job}": engine.oracle.store.revision(f"job:{job}")},
            ),
        )
        await engine.run_until_quiescent(AT)
        assert (await killed).decision == "applied"
    for _ in range(rounds):
        await _round(engine)
        assert engine.archive_view()["state"] == "working", engine.archive_view()
        await _drain(engine)
        _later(engine, days=2)
    return engine


async def _closed(engine: Engine) -> None:
    await engine.shutdown()
    assert engine.journal is not None
    engine.journal.close()


_CASES: dict[str, Callable[[Path], None]] = {
    "absent": lambda run: None,
    "no roots row": lambda run: _held(run, 1, 11, root_id=OTHER),
    "behind the cut": lambda run: _held(run, 1, 41),
    "up to the cut": lambda run: _held(run, 1, CUT + 1),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_the_archive_of_a_converted_root_reads_each_record_in_its_state(
    virtual: Path, case: str
) -> None:
    """from each starting state the worker stops in no round; the file is this layout;
    one cut row names the root; `record_state` gives 29 at or below the cut and 30 above;
    every row the file held keeps its bytes; the rounds prune the live store (DL-601)."""
    _CASES[case](virtual)
    held = _records(virtual) if case != "absent" else []
    root = _meta(virtual)["root_id"]

    async def scenario() -> None:
        engine = await _upgraded()
        assert _store(engine).first_seq() > CUT + 1
        await _closed(engine)

    _run(scenario)
    with closing(_archive(virtual)) as db:
        assert _rows(db, "SELECT value FROM meta WHERE key = 'layout'") == [(ARCHIVE_LAYOUT,)]
        assert _rows(db, "SELECT * FROM archive_cutovers") == [(root, "29", "30", CUT)]
        states = _rows(
            db, "SELECT seq, state_version FROM record_state WHERE root_id = ? ORDER BY seq", root
        )
    assert [seq for seq, _ in states] == list(range(1, states[-1][0] + 1)) and states[-1][0] > CUT
    assert all(state == ("29" if seq <= CUT else "30") for seq, state in states)
    assert set(held) <= set(_records(virtual))


@pytest.mark.parametrize("case", ["absent", "behind the cut"])
def test_the_worker_logs_the_layout_step_and_the_cut_once_after_they_commit(
    virtual: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """over two rounds: a file of the layout before is stepped once and a file this release
    created is not; the root's cut row is recorded once (DL-602)."""
    _CASES[case](virtual)
    root = _meta(virtual)["root_id"]

    async def scenario() -> None:
        await _closed(await _upgraded())

    _run(scenario)
    lines = [line for line in capsys.readouterr().err.splitlines() if "dsl41: archive " in line]
    step = (
        f"dsl41: archive run/archive.db: layout {PREVIOUS_LAYOUT} stepped to {ARCHIVE_LAYOUT}"
        " (DL-601)"
    )
    cut = f"dsl41: archive run/archive.db: recorded the cut of root {root} at seq {CUT} (DL-601)"
    assert lines == ([step] if case == "behind the cut" else []) + [cut]


def _stopped_without_writing(run: Path, reason: str) -> None:
    """The worker's first round stops with `reason`; the file holds no cut row and nothing
    of the batch; its layout step may have been committed."""
    before = _records(run)
    with closing(sqlite3.connect(run / "archive.db")) as db:
        cuts = _rows(db, "SELECT * FROM archive_cutovers") if _stepped(db) else []

    async def scenario() -> None:
        settings = _settings()
        engine = _armed(await _resume(AT, settings=settings), Path("run"), settings)
        await engine.run_until_quiescent(AT)
        await _round(engine)
        view = engine.archive_view()
        assert view["state"] == "stopped" and view["reason"] == reason
        await _closed(engine)

    _run(scenario)
    with closing(_archive(run)) as db:
        assert _rows(db, "SELECT * FROM archive_cutovers") == cuts
        assert _rows(db, "SELECT value FROM meta WHERE key = 'layout'") == [(ARCHIVE_LAYOUT,)]
    assert _records(run) == before


def _stepped(db: sqlite3.Connection) -> bool:
    return _rows(db, "SELECT value FROM meta WHERE key = 'layout'") == [(ARCHIVE_LAYOUT,)]


def test_an_archive_with_a_record_above_the_cut_stops_the_worker(virtual: Path) -> None:
    """a record of the root above the cut cannot be 29's; the worker stops (DL-601)."""
    _held(virtual, 1, CUT + 1)
    root = _meta(virtual)["root_id"]
    with closing(sqlite3.connect(virtual / "archive.db")) as db, db:
        db.execute(
            "INSERT INTO records SELECT root_id, ?, digest, at_utc, kind, actor, request_id,"
            " payload, archived_at FROM records WHERE root_id = ? AND seq = ?",
            (CUT + 1, root, CUT),
        )
    _stopped_without_writing(
        virtual,
        f"root {root}: the archive holds a record at seq {CUT + 1}, above the live store's"
        f" cutover at seq {CUT}",
    )


def test_an_archive_with_another_cut_for_the_root_stops_the_worker(virtual: Path) -> None:
    """a cut row for the root that is not the live store's stops the worker (DL-601)."""
    _held(virtual, 1, 41)
    root = _meta(virtual)["root_id"]
    with closing(Archive(virtual / "archive.db", _meta(virtual), lambda: STOP)):
        pass  # this release's open steps the layout
    with closing(sqlite3.connect(virtual / "archive.db")) as db, db:
        db.execute("INSERT INTO archive_cutovers VALUES (?, '29', '30', 40)", (root,))
    _stopped_without_writing(
        virtual,
        f"root {root}: the archive's cutover ('29', '30', 40) is not the live store's"
        f" ('29', '30', {CUT})",
    )


def test_an_archive_whose_root_row_disagrees_with_its_cut_stops_the_worker(
    virtual: Path,
) -> None:
    """The root's row names the state its records were written in; one that is not the
    cut's source stops the worker."""
    _held(virtual, 1, 41)
    root = _meta(virtual)["root_id"]
    with closing(sqlite3.connect(virtual / "archive.db")) as db, db:
        db.execute("UPDATE roots SET state_version = '28' WHERE root_id = ?", (root,))
    before = _records(virtual)

    async def scenario() -> None:
        settings = _settings()
        engine = _armed(await _resume(AT, settings=settings), Path("run"), settings)
        await engine.run_until_quiescent(AT)
        await _round(engine)
        view = engine.archive_view()
        assert view["state"] == "stopped"
        assert view["reason"] == f"root {root}: live journal disagrees with its archive cutover"
        await _closed(engine)

    _run(scenario)
    assert _records(virtual) == before


def test_a_root_of_this_release_takes_the_layout_step_and_no_cut(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """a root this release created, with an archive in the layout before: the file is
    stepped, no cut row is written, and the rounds copy and prune as they do (DL-601). The
    step is logged and no cut is (DL-602)."""
    from test_archive import T0, _start
    from test_archive import _resume as _resumed

    run = tmp_path / "run"

    async def created() -> None:
        engine = _start(run)
        await engine.run_until_quiescent(T0)
        _later(engine, days=2)
        await _round(engine)
        await _drain(engine)
        await _closed(engine)

    _run(created)
    with closing(sqlite3.connect(run / "archive.db")) as db, db:
        db.execute("DROP VIEW record_state")
        db.execute("DROP TABLE archive_cutovers")
        db.execute("UPDATE meta SET value = ? WHERE key = 'layout'", (PREVIOUS_LAYOUT,))
    held = _records(run)
    assert held

    async def resumed() -> None:
        engine = await _resumed(run, T0 + timedelta(days=4))
        await _round(engine)
        assert engine.archive_view()["state"] == "working"
        await _drain(engine)
        assert _store(engine).first_seq() > 1
        await _closed(engine)

    capsys.readouterr()
    _run(resumed)
    assert [line for line in capsys.readouterr().err.splitlines() if "dsl41: archive " in line] == [
        f"dsl41: archive {run / 'archive.db'}: layout {PREVIOUS_LAYOUT} stepped to"
        f" {ARCHIVE_LAYOUT} (DL-601)"
    ]
    assert "cutover_seq" not in _meta(run)
    with closing(_archive(run)) as db:
        assert _stepped(db)
        assert _rows(db, "SELECT * FROM archive_cutovers") == []
        assert {state for (state,) in _rows(db, "SELECT state_version FROM record_state")} == {"30"}
    assert set(held) <= set(_records(run))


def test_the_open_steps_only_the_layout_before(tmp_path: Path) -> None:
    """A file of any layout but this one and the one before is refused by name, unchanged."""
    path = tmp_path / "archive.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO meta VALUES ('layout', 'dsl41-archive-content-0')")
    path.chmod(0o600)
    with pytest.raises(runner_archive.ArchiveStopped, match="archive layout"):
        Archive(path, {"root_id": OTHER}, lambda: STOP)
