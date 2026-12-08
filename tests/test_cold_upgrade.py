"""The v29 offline coordinator's before-cut and watcher boundaries."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from dsl41.cold_upgrade import storage, watch
from dsl41.cold_upgrade.cli import Site


def test_conversion_keeps_store_only_rows_and_the_v29_frontier(tmp_path: Path) -> None:
    frontier = "2026-01-01T09:00:00"
    ghost = {"status": "SUCCESS", "run_number": 0, "state_rev": 7}
    original = {
        "state_version": 29,
        "position": {
            "frontier": frontier,
            "last_at": "2026-01-01T09:05:00",
            "ticks": [["decided", frontier]],
        },
        "oracle": {"jobs": {"decided": {"armed": True}, "undecided": {}, "foreign": ghost}},
        "runs": {"old": []},
    }
    with closing(sqlite3.connect(tmp_path / "engine.db")) as db:
        db.execute("CREATE TABLE snapshots(seq, state_version, data)")
        db.execute("INSERT INTO snapshots VALUES(?, ?, ?)", (4, 29, json.dumps(original).encode()))
        db.commit()

    identity = {
        "snapshot_seq": 4,
        "frontier": frontier,
        "decided": [["decided", frontier]],
        "jobs": ["decided", "undecided"],
    }
    converted, _ = storage.prepare_snapshot(tmp_path, identity)
    rows = converted["oracle"]
    assert converted["runs"] == {} and converted["state_version"] == 30
    assert converted["position"] == {"last_at": "2026-01-01T09:05:00"}
    assert rows["jobs"]["foreign"] == ghost
    assert rows["jobs"]["decided"]["armed"]
    assert rows["jobs"]["decided"]["schedule"] == {
        "boundary": frontier,
        "inclusive": False,
        "pending": None,
        "halt": None,
    }
    assert rows["jobs"]["undecided"]["schedule"]["inclusive"]
    assert rows["schedule_floor"] is None and rows["schedule_seq"] == 0
    with pytest.raises(RuntimeError, match="source lacks configured jobs"):
        storage.prepare_snapshot(tmp_path, {**identity, "jobs": ["missing"]})

    with pytest.raises(RuntimeError, match="source scheduler facts differ"):
        storage.prepare_snapshot(tmp_path, {**identity, "decided": []})


@pytest.mark.parametrize("bad", ["", "nine", None])
def test_v29_scheduler_frontier_is_required(bad: object) -> None:
    with pytest.raises(ValueError, match="scheduler frontier"):
        storage._v29_schedule_cut({"position": {"frontier": bad, "ticks": []}})


def test_v29_decisions_must_be_job_and_timestamp_pairs() -> None:
    with pytest.raises(ValueError, match="invalid v29 decided tick key"):
        storage._v29_schedule_cut(
            {"position": {"frontier": "2026-01-01T09:00:00", "ticks": [["one", 1]]}}
        )


@pytest.mark.parametrize("first", ["stale", "ignored"])
def test_settled_hold_refusal_allows_new_request_without_stealing_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    config = tmp_path / "site-engine.toml"
    config.touch()
    site = Site(
        config,
        tmp_path / "run",
        tmp_path / "maintenance",
        Path("/old/bin/python"),
        Path("/new/bin/python"),
        Path("/migr8/bin/python"),
        "old",
        "new",
        ("race", "other"),
        (),
    )
    rows = {
        "race": {
            "run_number": 0,
            "state_rev": 7,
            "status": "INACTIVE",
            "on_hold": False,
            "job_type": "FW",
        },
        "other": {
            "run_number": 0,
            "state_rev": 1,
            "status": "INACTIVE",
            "on_hold": False,
            "job_type": "CMD",
        },
    }
    sent: list[dict[str, Any]] = []
    reads: list[str | None] = []

    def request(_site: Site, cmd: str, **fields: Any) -> dict[str, Any]:
        if cmd == "status":
            name = fields.get("job")
            reads.append(name)
            jobs = rows if name is None else {name: rows[name]}
            return {"ok": True, "engine": "RUNNING", "baseline_id": "baseline", "jobs": jobs}
        sent.append(fields)
        job = fields["payload"]["job"]
        row = rows[job]
        reply = {"request_id": fields["request_id"], "decision": "applied", "index": len(sent)}
        if len(sent) == 1:
            row.update(run_number=1, state_rev=8, status="RUNNING")
            if first == "stale":
                return {**reply, "decision": "rejected", "code": "precondition_failed"}
            return {**reply, "revisions": {}}
        row["on_hold"] = True
        row["state_rev"] += 1
        return {**reply, "revisions": {f"job:{job}": row["state_rev"]}}

    monkeypatch.setattr(watch, "ask", request)
    monkeypatch.setattr(
        watch, "_active_meta", lambda _site: {"state_version": "29", "baseline_id": "baseline"}
    )
    monkeypatch.setattr(Site, "runtime", lambda *_: {})
    partial = watch.holds(site)
    assert partial["waiting"] == ["race"] and partial["jobs"]["other"]["owned"]
    assert sent[0]["expect"] == {"job:race": 7}
    rows["race"].update(status="SUCCESS", state_rev=9, on_hold=first == "ignored")
    reads.clear()
    finished = watch.holds(site)
    assert finished["complete"]
    assert reads == [None, "race", None]
    assert finished["jobs"]["race"]["refusals"][0]["event"] == sent[0]
    if first == "ignored":
        assert not finished["jobs"]["race"]["owned"] and len(sent) == 2
    else:
        assert finished["jobs"]["race"]["owned"] and len(sent) == 3
        assert sent[2]["request_id"] != sent[0]["request_id"]
        assert sent[2]["expect"] == {"job:race": 9}
    reads.clear()
    assert watch.holds(site) == finished
    assert reads == [None]
    rows["other"]["run_number"] += 1
    with pytest.raises(RuntimeError, match="other: maintenance hold or run changed"):
        watch.holds(site)


def test_replaced_hold_cannot_be_released_under_the_original_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "site-engine.toml"
    config.touch()
    site = Site(
        config,
        tmp_path / "run",
        tmp_path / "maintenance",
        Path("/old/bin/python"),
        Path("/new/bin/python"),
        Path("/migr8/bin/python"),
        "old",
        "new",
        ("watch",),
        ("watch",),
    )
    facts = {"watcher": True, "run": 1, "rev": 3, "attempt": "old"}
    operation = {"baseline": "baseline", "jobs": {"watch": {"before": facts}}}
    status = {
        "ok": True,
        "engine": "RUNNING",
        "baseline_id": "baseline",
        "applied_index": 7,
        "jobs": {"watch": {"run_number": 1, "on_hold": True, "state_rev": 5}},
    }

    def request(_site: Site, cmd: str, **fields: Any) -> dict[str, Any]:
        if cmd == "status":
            return status
        assert cmd == "transitions"
        assert fields == {"job": "watch", "transition": "OFF_HOLD", "cursor": [8, 0], "limit": 1}
        return {
            "ok": True,
            "baseline_id": "baseline",
            "applied_index": 7,
            "expired": False,
            "gaps": [],
            "entries": [{"transition": "OFF_HOLD", "seq": 9}],
        }

    monkeypatch.setattr(watch, "ask", request)
    with pytest.raises(RuntimeError, match="maintenance hold ownership changed"):
        watch._release_one(site, tmp_path / "release.json", operation, "watch", facts, 8)
    assert "off_hold" not in operation["jobs"]["watch"]


@pytest.mark.parametrize("blocked", ["mount", "parent"])
def test_rollback_topology_refuses_before_either_database_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    from dsl41.cold_upgrade import cli

    config = tmp_path / "engine.toml"
    config.touch()
    parent = tmp_path / "runs"
    run_root = parent / "engine"
    run_root.mkdir(parents=True)
    site = Site(
        config,
        run_root,
        tmp_path / "maintenance",
        Path("/old/bin/python"),
        Path("/new/bin/python"),
        Path("/migr8/bin/python"),
        "old",
        "new",
        (),
        (),
    )
    for name in ("archive.db", "engine.db", "leader.lock", "archive.db.lock"):
        (run_root / name).write_text(name)
    site.create_state()
    if blocked == "mount":
        monkeypatch.setattr(cli, "_mountpoint", lambda path: path == run_root)
        reason = "run root must be a directory rather than a mountpoint"
    else:
        access = cli.os.access
        monkeypatch.setattr(
            cli.os, "access", lambda path, *a, **kw: path != parent and access(path, *a, **kw)
        )
        reason = "service user needs a writable, searchable parent"
    before = storage.manifest(run_root)
    with pytest.raises(RuntimeError, match=reason):
        cli.check(site)
    with pytest.raises(RuntimeError, match=reason):
        cli.convert(site)
    assert storage.manifest(run_root) == before
    assert not site.path("source.json").exists()
    assert not site.path("backup").exists()


def test_readmission_keeps_the_service_binding_after_a_config_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsl41.cold_upgrade import cli

    config = tmp_path / "engine.toml"
    config.write_text("original")
    run_root = tmp_path / "run"
    run_root.mkdir()
    site = Site(
        config,
        run_root,
        tmp_path / "maintenance",
        Path("/old/bin/python"),
        Path("/new/bin/python"),
        Path("/migr8/bin/python"),
        "old",
        "new",
        (),
        (),
    )
    for name in ("leader.lock", "archive.db.lock"):
        (run_root / name).touch()
    site.create_state()
    backup = site.path("backup")
    backup.mkdir()
    identity = {"root_id": "root", "baseline_id": "base", "last_source_seq": 15}
    source = {"site": site.binding(), "identity": identity, "backup": storage.manifest(backup)}
    storage.persist(site.path("verified.json"), {})
    storage.persist(site.path("archive-handoff.json"), {"digest": "archive"})
    pristine_calls: list[str] = []

    def check_pristine(*_args: Any) -> dict[str, Any]:
        pristine_calls.append(config.read_text())
        return {}

    def check_pair(_site: Site, target: bool, saved: dict[str, Any]) -> None:
        assert target and saved == identity

    monkeypatch.setattr(cli, "_verified", lambda _site: source)
    monkeypatch.setattr(cli, "_check_pair", check_pair)
    monkeypatch.setattr(storage, "verified_conversion", check_pristine)
    monkeypatch.setattr(Site, "runtime", lambda _site, _target: {"digest": "new"})
    first = cli.admit(site)
    cli.inhibit(site)
    config.write_text("edited")
    assert cli.admit(site) == first
    assert pristine_calls == ["original"]


def test_whole_root_copy_retries_its_own_enospc_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    original = tmp_path / "root"
    original.mkdir()
    (original / "engine.db").write_bytes(b"sealed engine content")
    closed = original / "closed"
    closed.mkdir()
    (closed / "state").write_bytes(b"completed copy")
    closed.chmod(0o555)
    inventory = storage.manifest(original)
    destination = tmp_path / "backup"
    stage = tmp_path / ".backup.copying"
    intent = tmp_path / ".backup.copying.json"
    copytree = storage.shutil.copytree

    def stop_during_copy(source: Path, copying: Path, **options: Any) -> None:
        def stop(src: str, dst: str) -> None:
            if Path(src).name != "engine.db":
                storage.shutil.copy2(src, dst)
                return
            with Path(dst).open("wb") as output:
                output.write(Path(src).read_bytes()[:2])
            raise OSError(errno.ENOSPC, "fixture target is full")

        with monkeypatch.context() as recursive:
            recursive.setattr(storage.shutil, "copytree", copytree)
            copytree(source, copying, copy_function=stop, **options)

    with monkeypatch.context() as fault:
        fault.setattr(storage.shutil, "copytree", stop_during_copy)
        with pytest.raises(storage.shutil.Error, match="fixture target is full"):
            storage.clone_root(original, destination, inventory)
    assert not destination.exists() and intent.is_file()
    assert (stage / "engine.db").read_bytes() == b"se"
    assert storage.manifest(stage / "closed") == storage.manifest(closed)
    foreign = stage / "unexpected"
    foreign.symlink_to(original)
    with pytest.raises(RuntimeError, match="unsafe or unexpected interrupted copy path"):
        storage.clone_root(original, destination, inventory)
    assert foreign.is_symlink() and storage.manifest(original) == inventory
    assert storage.manifest(stage / "closed") == storage.manifest(closed)
    foreign.unlink()
    storage.clone_root(original, destination, inventory)
    assert storage.manifest(destination) == inventory
    assert storage.manifest(original) == inventory
    assert not stage.exists() and not intent.exists()
    storage.clone_root(original, destination, inventory)
    assert storage.manifest(destination) == inventory


def test_whole_root_copy_recognizes_a_published_destination_after_lost_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = tmp_path / "root"
    original.mkdir()
    (original / "engine.db").write_bytes(b"sealed engine content")
    inventory = storage.manifest(original)
    destination = tmp_path / "restore-root"
    stage = tmp_path / ".restore-root.copying"
    intent = tmp_path / ".restore-root.copying.json"
    rename = Path.rename

    def die_after_publication(self: Path, target: Path) -> Path:
        renamed = rename(self, target)
        if target == destination:
            raise RuntimeError("fixture lost the copy acknowledgment")
        return renamed

    with monkeypatch.context() as fault:
        fault.setattr(Path, "rename", die_after_publication)
        with pytest.raises(RuntimeError, match="fixture lost the copy acknowledgment"):
            storage.clone_root(original, destination, inventory)
    assert storage.manifest(destination) == inventory and not stage.exists() and intent.exists()
    storage.clone_root(original, destination, inventory)
    assert storage.manifest(destination) == inventory and not intent.exists()
