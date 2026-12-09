"""The installation's offline step uses the native root and archive without creating either."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dsl41.cold_upgrade import cli, storage
from dsl41.cold_upgrade import upgrade as action
from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_archive import Archive
from dsl41.runner_clock import EngineError, VirtualClock
from dsl41.runner_config import load_settings
from dsl41.runner_startup import resume_run, start_run

OPEN = datetime(2027, 1, 1)
SOURCE = "insert_job: work\njob_type: c\ncommand: true\n"


@pytest.fixture
def installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    root = tmp_path / "run"
    config = tmp_path / "dsl41.toml"
    config.write_text(f'format_version = 1\n[engine]\nrun_root = "{root}"\n')
    monkeypatch.setattr(sys, "argv", ["dsl41-cold", "upgrade", "--config", str(config)])

    def invoke(expected: int = 0):
        assert cli.main() == expected
        captured = capsys.readouterr()
        return captured.err if expected else json.loads(captured.out)

    return root, invoke


def _never_lookup(*args, **kwargs):
    raise AssertionError("current and fresh roots need no companion runtime")


async def _start_then_stop(root: Path) -> dict[str, str]:
    engine = start_run(
        lower_source(SOURCE),
        root,
        clock=VirtualClock(OPEN),
        adapters={"CMD": FakeAdapter()},
        settings=load_settings(root, create=False),
    )
    try:
        await engine.run_until_quiescent(OPEN)
        return engine.journal.store.meta()
    finally:
        await engine.shutdown()
        engine.journal.close()


def _no_change(root: Path, operation: Callable[[], object]):
    before = storage.manifest(root)
    answer = operation()
    assert storage.manifest(root) == before
    return answer


@pytest.mark.parametrize("exists", [False, True])
def test_empty_installation_creates_nothing(installation, monkeypatch, exists: bool) -> None:
    root, invoke = installation
    if exists:
        root.mkdir()
    monkeypatch.setattr(action, "identify", _never_lookup)
    assert invoke()["status"] == "fresh root"
    assert root.exists() is exists
    if exists:
        assert not list(root.iterdir())


@pytest.mark.parametrize(
    ("artifact", "contents", "reason"),
    [
        ("engine.db", b"", "cannot inspect live store"),
        ("journal.jsonl", b"old\n", "1.x run root"),
        ("engine.db-wal", b"old", "engine.db-wal"),
        ("archive.db", b"", "archive.db"),
        ("leader.lock", b'{"pid": 1000}', "leader.lock records a prior start"),
        ("runs/job/evidence", b"old", "runs evidence"),
        (storage.OFFLINE_STATE_DIR + "/root.json", b"{}", "no engine.db"),
    ],
)
def test_missing_engine_with_prior_evidence_is_damaged(
    installation, monkeypatch, artifact, contents, reason
) -> None:
    root, invoke = installation
    evidence = root / artifact
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(contents)
    monkeypatch.setattr(action, "identify", _never_lookup)
    assert reason in _no_change(root, lambda: invoke(2))


@pytest.mark.parametrize("archive_kind", ["default_missing", "disabled", "external"])
def test_current_pair_is_read_only_before_and_after_real_work(
    installation, tmp_path, monkeypatch, archive_kind
) -> None:
    root, invoke = installation
    root.mkdir()
    external = tmp_path / "shared.db"
    if archive_kind == "disabled":
        (root / "engine.toml").write_text("archive_days = 0\n")
    elif archive_kind == "external":
        (root / "engine.toml").write_text(f'archive_path = "{external}"\n')
    meta = asyncio.run(_start_then_stop(root))
    if archive_kind == "external":
        with closing(Archive(external, meta, lambda: datetime(2027, 1, 1, tzinfo=UTC))):
            pass

    def current():
        answer = _no_change(root, invoke)
        assert answer["status"] == "already current" and answer["state_version"] == 30

    monkeypatch.setattr(action, "identify", _never_lookup)
    if archive_kind == "external":
        monkeypatch.setattr(storage, "inspect", _never_lookup)
        before_archive = external.read_bytes()
    current()
    current()

    async def advance() -> None:
        at = OPEN + timedelta(minutes=1)
        engine = await resume_run(
            lower_source(SOURCE),
            root,
            clock=VirtualClock(at),
            adapters={"CMD": FakeAdapter()},
            settings=load_settings(root, create=False),
        )
        try:
            engine.inject(Event(at=at, kind="STARTJOB", payload={"job": "work"}))
            await engine.run_until_quiescent(at)
            assert engine.oracle.store.job["work"].status == "SUCCESS"
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(advance())
    current()
    if archive_kind == "external":
        assert external.read_bytes() == before_archive
    else:
        assert not (root / "archive.db").exists()


def test_archive_layout_read_includes_committed_wal(installation, tmp_path) -> None:
    root, invoke = installation
    root.mkdir()
    archive = tmp_path / "shared.db"
    (root / "engine.toml").write_text(f'archive_path = "{archive}"\n')
    meta = asyncio.run(_start_then_stop(root))
    with closing(Archive(archive, meta, lambda: datetime(2027, 1, 1, tzinfo=UTC))):
        pass
    with closing(sqlite3.connect(archive)) as db:
        db.execute("UPDATE meta SET value = 'foreign-wal-layout' WHERE key = 'layout'")
        db.commit()
        wal = Path(f"{archive}-wal")
        assert wal.stat().st_size
        before = (archive.read_bytes(), wal.read_bytes())
        assert "foreign-wal-layout" in _no_change(root, lambda: invoke(2))
        assert before == (archive.read_bytes(), wal.read_bytes())


def test_busy_native_root_refuses_the_offline_command(installation) -> None:
    root, invoke = installation

    async def scenario():
        engine = start_run(
            lower_source(SOURCE), root, clock=VirtualClock(OPEN), adapters={"CMD": FakeAdapter()}
        )
        try:
            assert "leader.lock lock is busy" in _no_change(root, lambda: invoke(2))
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(scenario())


def test_unknown_state_version_refuses_without_inspecting_old_tools(installation, monkeypatch):
    root, invoke = installation
    asyncio.run(_start_then_stop(root))
    storage.publish_state(root / "engine.db", "30", "28")
    monkeypatch.setattr(action, "identify", _never_lookup)
    assert "state version '28'" in _no_change(root, lambda: invoke(2))


def test_unowned_mixed_pair_refuses_without_retaining_preparation(installation, monkeypatch):
    root, invoke = installation
    meta = asyncio.run(_start_then_stop(root))
    with closing(Archive(root / "archive.db", meta, lambda: datetime(2027, 1, 1, tzinfo=UTC))):
        pass
    storage.publish_state(root / "engine.db", "30", "29")
    monkeypatch.setattr(action, "identify", _never_lookup)
    assert "invalid database pair" in _no_change(root, lambda: invoke(2))


def test_whole_root_copy_excludes_its_authenticated_internal_workspace(installation) -> None:
    root, _ = installation
    meta = asyncio.run(_start_then_stop(root))
    original = storage.manifest(root)
    work = root / storage.OFFLINE_STATE_DIR
    action._workspace(root, work, meta, started=False)
    action._workspace(root, work, meta, started=True)
    assert storage.manifest(root, exclude_offline=True) == original
    cut = work / storage.inventory_digest(original)
    cut.mkdir()
    backup = cut / "backup"
    storage.clone_root(root, backup, original, exclude_offline=True)
    assert storage.manifest(backup) == original == storage.manifest(root, exclude_offline=True)


def test_pending_epoch_cannot_be_started_as_a_native_current_root(installation) -> None:
    root, _ = installation
    asyncio.run(_start_then_stop(root))
    pending = storage.PENDING_STATE_PREFIX + "0" * 64
    storage.publish_state(root / "engine.db", "30", pending)
    with pytest.raises(EngineError, match="state version v29-to-v30-pending"):
        asyncio.run(
            resume_run(
                lower_source(SOURCE),
                root,
                clock=VirtualClock(OPEN),
                adapters={"CMD": FakeAdapter()},
            )
        )
