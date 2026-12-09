"""Stopped-store checks and the v29 worker for the v29-to-v30 conversion."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    from dsl41.runner_config import Configuration

SOURCE_LAYOUT = "dsl41-archive-content-1"
TARGET_LAYOUT = "dsl41-archive-content-2"
TARGET_STATE = 30
OFFLINE_STATE_DIR = ".dsl41-v29-to-v30"
PENDING_STATE_PREFIX = "v29-to-v30-pending:"
ARCHIVE_TABLES = (
    "roots",
    "records",
    "sets",
    "transitions",
    "job_runs",
    "job_records",
    "configs",
    "histories",
    "lists",
    "list_entries",
    "observations",
    "coverage",
)
ARCHIVE_BATCH_SIZE = 256
Json: TypeAlias = dict[str, Any]
Inventory: TypeAlias = dict[str, list[int | str]]


def require(condition: object, detail: str) -> None:
    if not condition:
        raise RuntimeError(detail)


def json_object(data: bytes | str) -> Json:
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def json_file(path: Path) -> Json:
    return json_object(path.read_bytes())


def persist(path: Path, value: Json) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as fh:
        tmp = Path(fh.name)
        json.dump(value, fh, sort_keys=True, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def lock(path: Path, kind: int = fcntl.LOCK_EX) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        require(
            stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
            f"invalid lock {path}",
        )
        require(os.path.samestat(before, path.lstat()), f"lock was replaced {path}")
        try:
            fcntl.flock(fd, kind | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"{path.name} lock is busy") from exc
        yield fd
        require(os.path.samestat(before, path.lstat()), f"lock was replaced {path}")
    finally:
        os.close(fd)


def digest(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def inventory_digest(inventory: Inventory) -> str:
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def _offline_source_paths(root: Path) -> Iterator[Path]:
    for directory, subdirectories, files in root.walk():
        if directory == root and OFFLINE_STATE_DIR in subdirectories:
            subdirectories.remove(OFFLINE_STATE_DIR)
        for name in chain(subdirectories, files):
            yield directory / name


def manifest(root: Path, *, exclude_offline: bool = False) -> Inventory:
    require(root.is_dir() and not root.is_symlink(), f"invalid root {root}")
    files: Inventory = {".": [stat.S_IMODE(root.stat().st_mode), "directory"]}
    paths = _offline_source_paths(root) if exclude_offline else root.rglob("*")
    for path in sorted(paths):
        mode = path.lstat()
        if stat.S_ISDIR(mode.st_mode):
            files[str(path.relative_to(root))] = [
                stat.S_IMODE(mode.st_mode),
                "directory",
            ]
            continue
        require(
            stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1,
            f"unsupported file {path}",
        )
        files[str(path.relative_to(root))] = [stat.S_IMODE(mode.st_mode), digest(path)]
    return files


def _discard_copy(staged: Path, expected: Inventory) -> None:
    """Remove an owned, uncommitted copy with no foreign paths or links."""
    device = staged.parent.stat().st_dev
    read_only: list[tuple[Path, os.stat_result]] = []
    for path in chain((staged,), staged.rglob("*")):
        name = str(path.relative_to(staged))
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        known = expected.get(name)
        require(
            known is not None
            and info.st_uid == os.geteuid()
            and info.st_dev == device
            and (
                (directory and known[1] == "directory")
                or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and known[1] != "directory")
            ),
            f"unsafe or unexpected interrupted copy path {path}",
        )
        if directory and not info.st_mode & stat.S_IWUSR:
            read_only.append((path, info))
    require(
        getattr(shutil.rmtree, "avoids_symlink_attacks", False), "safe copy cleanup is unavailable"
    )
    for path, info in read_only:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require(os.path.samestat(info, os.fstat(fd)), f"copy path was replaced {path}")
            os.fchmod(fd, stat.S_IMODE(info.st_mode) | stat.S_IWUSR)
        finally:
            os.close(fd)
    shutil.rmtree(staged)
    sync_dir(staged.parent)


def _flush_copy(root: Path, expected: Inventory) -> None:
    for name, (_, description) in reversed(tuple(expected.items())):
        path = root / name
        if description == "directory":
            sync_dir(path)
        else:
            with path.open("rb") as stream:
                os.fsync(stream.fileno())


def clone_root(
    source: Path, destination: Path, expected: Inventory, *, exclude_offline: bool = False
) -> None:
    """Publish an independently verified whole-root copy; retry only its own private stage."""
    stage = destination.with_name(f".{destination.name}.copying")
    intent = stage.with_name(stage.name + ".json")
    inventory = inventory_digest(expected)
    owner = {"source": str(source), "destination": str(destination), "inventory": inventory}
    pending = os.path.lexists(intent)
    if pending:
        info = intent.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and json_file(intent) == owner,
            f"copy intent does not match {destination}",
        )
    if os.path.lexists(destination):
        require(not os.path.lexists(stage), f"unexpected copy stage beside {destination}")
        require(manifest(destination) == expected, f"existing copy differs: {destination}")
    else:
        if not pending:
            require(not os.path.lexists(stage), f"no ownership evidence for copy stage {stage}")
            persist(intent, owner)
        elif os.path.lexists(stage):
            _discard_copy(stage, expected)
        stage.mkdir(mode=0o700)

        def ignore_work(directory: str, _names: list[str]) -> list[str]:
            return [OFFLINE_STATE_DIR] if directory == str(source) else []

        shutil.copytree(
            source, stage, dirs_exist_ok=True, ignore=ignore_work if exclude_offline else None
        )
        require(manifest(stage) == expected, "whole-root copy differs")
        _flush_copy(stage, expected)
        require(not os.path.lexists(destination), f"copy destination appeared: {destination}")
        stage.rename(destination)
    sync_dir(destination.parent)
    if os.path.lexists(intent):
        intent.unlink()
        sync_dir(intent.parent)


@contextmanager
def inspect(path: Path) -> Iterator[sqlite3.Connection]:
    """A WAL-aware copy confines reader-created SQLite sidecars to scratch."""
    with tempfile.TemporaryDirectory(prefix="cold-read-") as directory:
        copy = Path(directory) / path.name
        shutil.copyfile(path, copy)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists():
                shutil.copyfile(sidecar, copy.with_name(copy.name + suffix))
        with closing(sqlite3.connect(f"{copy.as_uri()}?mode=ro", uri=True)) as db:
            yield db


def meta(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT key, value FROM meta"))


def publish_state(live: Path, before: str, after: str) -> None:
    """Durably change the live format under the native leader fence (DL-594)."""
    with closing(sqlite3.connect(f"{live.as_uri()}?mode=rw", uri=True)) as db:
        db.execute("PRAGMA synchronous=FULL")
        if sys.platform == "darwin":
            db.execute("PRAGMA fullfsync=ON")
        result = db.execute(
            "UPDATE meta SET value = ? WHERE key = 'state_version' AND value = ?", (after, before)
        )
        require(result.rowcount == 1, f"{live}: live format changed before publication")
        db.commit()
    sync_dir(live.parent)


def archive_path(root: Path) -> Path:
    from dsl41.runner_config import load_settings

    settings = load_settings(root, create=False)
    path = settings.archive_file(root)
    if path != root / "archive.db" or path is None:
        raise ValueError("conversion requires the canonical private archive")
    require(
        settings.archive_path in (None, "archive.db"),
        "explicit archive aliases are unsupported",
    )
    require(
        path.is_file() and path.resolve() == path,
        "the private archive must exist at its own path",
    )
    assert path is not None
    return path


def no_live_processes(root: Path, root_id: str) -> list[int]:
    from dsl41.runner_procid import ProcessIdentity, group_may_have_live_member, ours

    observed = []
    for file in sorted((root / "runs").glob("*/*/spawn.json")):
        data = json_file(file)
        for prefix in ("wrapper", "command"):
            pid = data.get(f"{prefix}_pid")
            if pid is not None:
                require(
                    not ProcessIdentity(pid, data.get(f"{prefix}_start_time")).alive(),
                    f"{file} has a live {prefix}",
                )
                observed.append(pid)
        if pgid := data.get("command_pgid"):
            require(
                not group_may_have_live_member(pgid),
                f"{file} has an occupied recorded process group",
            )
    if sys.platform == "linux":
        scan = ours(f"{root_id}.")
        require(
            scan.error is None and not scan.pids and not scan.skipped,
            f"root process scan failed: {scan}",
        )
    return observed


def _v29_schedule_cut(raw: Json) -> tuple[str, list[list[str]]]:
    """Read the v29 scheduler frontier and decided keys from its snapshot payload (DL-594)."""
    position = raw.get("position")
    if not isinstance(position, dict) or not isinstance(position.get("frontier"), str):
        raise ValueError("source lacks its scheduler frontier")
    try:
        frontier = datetime.fromisoformat(position["frontier"]).isoformat()
    except ValueError as exc:
        raise ValueError("invalid v29 scheduler frontier") from exc
    ticks = position.get("ticks")
    if ticks is None:
        ticks = []
    if not isinstance(ticks, list):
        raise ValueError("invalid v29 decided tick list")
    decided: set[tuple[str, str]] = set()
    for tick in ticks:
        if not isinstance(tick, list) or len(tick) != 2:
            raise ValueError("invalid v29 decided tick key")
        job, at = tick
        if not isinstance(job, str) or not isinstance(at, str):
            raise ValueError("invalid v29 decided tick key")
        decided.add((job, at))
    return frontier, [[job, at] for job, at in sorted(decided)]


def _check_main_config_capture(configuration: Configuration, *, where: str) -> None:
    """Check the stored source views the ordinary main-config start reads (DL-437)."""
    from dsl41 import main_config
    from dsl41.reload_plan import RereadRefused

    require(
        configuration.source_capture,
        f"{where}: main-config restart requires a stored main-config capture",
    )
    try:
        estate = main_config.decoded_parts(configuration.source_capture, applied=configuration)
        main_config.source_baseline(estate)
    except (ValueError, RereadRefused, KeyError, TypeError) as exc:
        raise ValueError(f"{where}: unreadable stored main-config capture: {exc}") from exc


def check(root: Path, *, native: bool = False) -> Json:
    """Read a clean v29 stop. The coordinator repeats this check under both native locks."""
    from dsl41.runner_journal import load_configuration
    from dsl41.runner_ledger import STATE_MACHINE_VERSION
    from dsl41.runner_startup import (
        _inspect_store,
        _load_active_configuration,
        _read_stored,
        _watch_changes,
    )

    require(STATE_MACHINE_VERSION == 29, "eligibility requires the installed v29 runtime")
    require(root.resolve() == root, "root path must be canonical")
    if not native:
        manifest(root)
    archive = archive_path(root)
    live = root / "engine.db"
    with _inspect_store(live) as store:
        identity = store.meta()
        require(identity.get("state_version") == "29", "source is not v29")
        require(
            identity.get("root_id") and identity.get("baseline_id"),
            "source has no durable identity",
        )
        durable = _read_stored(store, live)
        snapshot = durable.snapshot
        if snapshot is None:
            raise ValueError("source has no snapshot")
        clean = list(store.read_from(snapshot.seq - 1))
        require(len(clean) == 2, "expected only the clean shutdown and snapshot anchor")
        (seq, stopped), (marker, snap_record) = clean
        require(
            seq == snapshot.seq
            and stopped.kind == "engine"
            and stopped.payload == {"event": "clean_shutdown", "at": stopped.at_utc.isoformat()}
            and marker == seq + 1 == store.last_seq()
            and snap_record.kind == "engine"
            and snap_record.payload
            == {
                "event": "snapshot",
                "seq": seq,
                "at": snap_record.at_utc.isoformat(),
            },
            "not a matching clean shutdown and snapshot marker",
        )
        if not native:
            require(durable.tail.open.floor() is None, "source has unsettled attempts or debts")
        require(
            snapshot.frontiers.applied_index == snapshot.frontiers.committed_index,
            "unapplied input",
        )
        require(
            durable.rev == store.current_config_rev(),
            "latest configuration is not applied",
        )
        if native:
            configuration = _load_active_configuration(store, durable.rev, where=str(live))
            _check_main_config_capture(configuration, where=str(live))
        else:
            configuration = load_configuration(store, durable.rev, where=str(live))
        stored = store.latest_snapshot()
        if stored is None or (stored.seq, stored.state_version) != (snapshot.seq, 29):
            raise ValueError("stored snapshot disagrees with the validated v29 cut")
        frontier, decided = _v29_schedule_cut(json_object(stored.data))
        require(
            configuration.catalog.jobs.keys() <= snapshot.rows.jobs.keys(),
            "configured job missing from the source snapshot",
        )
        opened = durable.tail.open
        native_facts = {}
        if native:
            require(opened.update is None, "clean v29 stop has an unfinished configuration intent")
            for attempt in opened.attempts.values():
                job = configuration.catalog.jobs.get(attempt.job)
                require(
                    job is not None and job.job_type == "FW",
                    f"clean v29 stop has an unresolved non-watcher attempt {attempt.attempt}",
                )
            latest = _watch_changes(
                store, durable.tail, snapshot.seq, configuration.catalog, str(live)
            )
            native_facts = {
                "native": True,
                "watch_changes": {
                    attempt.job: change_seq
                    for attempt in opened.attempts.values()
                    if (change_seq := latest.get(attempt.job, 0)) > attempt.seq
                },
            }
        else:
            require(
                not (snapshot.rows.wake_owed or snapshot.rows.woken or snapshot.rows.seeded),
                "source has unpaid configuration work",
            )
            require(
                not any(
                    snapshot.rows.jobs[name].status in ("STARTING", "RUNNING", "QUE_WAIT")
                    for name in configuration.catalog.jobs
                ),
                "source has unpaid or live job work",
            )
        job_cut = {
            name: {
                "held": row.on_hold,
                "run": row.run_number,
                "rev": row.state_rev,
                "attempt": snapshot.open.dispatches.get(name, {}).get("attempt"),
                "watcher": configuration.catalog.jobs[name].job_type == "FW",
            }
            for name, row in snapshot.rows.jobs.items()
            if name in configuration.catalog.jobs
        }
        histories = store.histories()
        first = store.first_seq()
    with inspect(archive) as db:
        integrity(db)
        require(meta(db).get("layout") == SOURCE_LAYOUT, "unsupported archive layout")
        roots = db.execute("SELECT root_id, state_version FROM roots").fetchall()
        require(
            roots in ([], [(identity["root_id"], "29")]),
            "archive is not private to this v29 root",
        )
        archived = db.execute("SELECT MAX(seq) FROM records").fetchone()[0]
        require(
            archived is None or archived <= marker,
            "archive has records beyond the live cut",
        )
        for table in ARCHIVE_TABLES:
            foreign = db.execute(
                f"SELECT 1 FROM {table} WHERE root_id <> ? LIMIT 1",
                (identity["root_id"],),
            )
            require(foreign.fetchone() is None, f"archive has a foreign root in {table}")
    return {
        "root_id": identity["root_id"],
        "baseline_id": identity["baseline_id"],
        "snapshot_seq": seq,
        "first_source_seq": first,
        "last_source_seq": marker,
        "last_archived_seq": archived,
        "admission_index": snapshot.frontiers.applied_index,
        "config_rev": durable.rev,
        "frontier": frontier,
        "decided": decided,
        "jobs": sorted(configuration.catalog.jobs),
        "job_cut": job_cut,
        "source_histories": histories,
        "observed_spool_pids": no_live_processes(root, identity["root_id"]),
        **native_facts,
    }


def integrity(db: sqlite3.Connection) -> None:
    require(
        db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
        "SQLite integrity check failed",
    )


def capture_archive(root: Path, *, live: Path, fence: int) -> Json:
    """Use stock take/check for an empty batch and every bounded batch in the range."""
    from dsl41.runner_archive import Archive, ArchiveStopped, _image, _stamp
    from dsl41.runner_startup import _inspect_store

    def now() -> datetime:
        return datetime.now(UTC)

    class FencedArchive(Archive):
        @staticmethod
        def _lock(real: Path) -> int:
            held = os.fstat(fence)
            require(
                os.path.samestat(held, Path(f"{real}.lock").lstat()),
                "archive fence was replaced",
            )
            return os.dup(fence)

    try:
        with _inspect_store(live / "engine.db") as store:
            first = store.first_seq()
            end = store.last_seq() + 1
            require(
                first < end <= store.last_seq() + 1,
                "archive copy bounds outside retained records",
            )
            with closing(FencedArchive(root / "archive.db", store.meta(), now)) as archive:
                empty = store.raw_batch(first, first, ARCHIVE_BATCH_SIZE)
                image = _image(empty, archive.meta, _stamp(now()))
                archive.take(image)
                archive.check(image)
                known = set(image.configs)
                sizes = []
                for low in range(first, end, ARCHIVE_BATCH_SIZE):
                    high = min(low + ARCHIVE_BATCH_SIZE, end)
                    batch = store.raw_batch(low, high, ARCHIVE_BATCH_SIZE, known)
                    require(
                        [record[0] for record in batch.records] == list(range(low, high)),
                        f"missing retained archive source row in {low}..{high - 1}",
                    )
                    image = _image(batch, archive.meta, _stamp(now()))
                    archive.take(image)
                    archive.check(image)
                    known.update(image.configs)
                    sizes.append(len(batch.records))
    except ArchiveStopped as exc:
        raise RuntimeError(f"archive handoff refused: {exc}") from exc
    return {
        "empty_rows": len(empty.records),
        "nonempty_rows": sum(sizes),
        "verified_batches": sizes,
    }


def archive_data_digest(db: sqlite3.Connection) -> str:
    """Bind all stock archive rows, including the derived sets and source configurations."""
    content = hashlib.sha256()
    for table in ARCHIVE_TABLES:
        content.update(table.encode())
        columns = len(db.execute(f"PRAGMA table_info({table})").fetchall())
        order = ",".join(str(number) for number in range(1, columns + 1))
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            content.update(json.dumps(row, default=lambda value: {"blob": value.hex()}).encode())
            content.update(b"\n")
    return content.hexdigest()


def archive_lineage(root: Path, backup: Path, identity: Json) -> Json:
    """Check the stock line views against the backup archive and the v29 journal bytes."""
    first, last = identity["first_source_seq"], identity["last_source_seq"]
    root_id = identity["root_id"]
    states = (
        "SELECT seq, history, state FROM current_line WHERE root_id = ? AND seq <= ? ORDER BY seq"
    )
    fields = "seq, history, at_utc, kind, actor, request_id, payload"
    line = f"SELECT {fields} FROM line_records WHERE root_id = ? AND seq <= ? ORDER BY seq"
    with (
        inspect(root / "archive.db") as db,
        inspect(backup / "archive.db") as previous,
        inspect(backup / "engine.db") as source,
    ):
        current_states = db.execute(states, (root_id, last)).fetchall()
        previous_states = previous.execute(states, (root_id, last)).fetchall()
        current_records = db.execute(line, (root_id, last)).fetchall()
        previous_records = previous.execute(line, (root_id, last)).fetchall()
        known_before = {row for row in previous_states if row[2] != "not archived"}
        require(
            known_before <= set(current_states),
            "stock archive lost or relabelled an existing line state",
        )
        require(
            set(previous_records) <= set(current_records),
            "stock archive lost or changed existing line bytes",
        )
        archived = [row for row in current_records if first <= row[0]]
        source_records = source.execute(
            "SELECT seq, at_utc, kind, actor, request_id, CAST(payload AS TEXT) FROM journal ORDER BY seq"
        ).fetchall()
        require(
            [row[:1] + row[2:] for row in archived] == source_records,
            "stock archive line does not hold the eligible v29 journal bytes",
        )
        histories = identity["source_histories"]
        expected = [
            (
                seq,
                next(
                    (history for history, start in reversed(histories) if start <= seq),
                    None,
                ),
                "on line",
            )
            for seq in range(first, last + 1)
        ]
        require(
            [row for row in current_states if row[0] >= first] == expected,
            "retained journal does not appear on its original archive line",
        )
        require(
            [row for row in current_states if row[0] < first]
            == [row for row in previous_states if row[0] < first],
            "invented older archive observations",
        )
        older_coverage = "SELECT first_seq, min(last_seq, ?), state FROM coverage WHERE root_id = ? AND first_seq < ? ORDER BY first_seq"
        bounds = (first - 1, root_id, first)
        require(
            db.execute(older_coverage, bounds).fetchall()
            == previous.execute(older_coverage, bounds).fetchall(),
            "invented older archive coverage",
        )
    return {
        "first_retained": first,
        "last_v29": last,
        "prior_known": len(known_before),
        "matched_retained": len(archived),
        "prior_not_archived": len(previous_states) - len(known_before),
        "now_on_line": len(expected),
        "older_unavailable": sum(
            seq < first and state == "not archived" for seq, _, state in current_states
        ),
    }


def verify_handoff(root: Path, identity: Json, expected: str) -> None:
    with inspect(root / "archive.db") as db:
        integrity(db)
        require(
            archive_data_digest(db) == expected,
            "archive data differs from the verified v29 handoff",
        )
        if meta(db).get("layout") == TARGET_LAYOUT:
            require(
                db.execute("SELECT * FROM archive_cutovers").fetchall()
                == [
                    (
                        identity["root_id"],
                        "29",
                        str(TARGET_STATE),
                        identity["last_source_seq"],
                    ),
                ],
                "bad archive cutover binding",
            )
            require(
                db.execute("SELECT DISTINCT state_version FROM record_state").fetchall()
                == [("29",)],
                "false archive state provenance",
            )


def check_pair(root: Path) -> tuple[str, str]:
    with inspect(root / "engine.db") as live, inspect(root / "archive.db") as archive:
        return meta(live)["state_version"], meta(archive)["layout"]


def prepare_snapshot(backup: Path, identity: Json) -> tuple[Json, str]:
    """Prepare the new snapshot shape from verified v29 facts without running recurrence."""
    with inspect(backup / "engine.db") as old:
        seq, version, data = old.execute(
            "SELECT seq, state_version, data FROM snapshots ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    raw = json.loads(data)
    require(
        (seq, version, raw["state_version"]) == (identity["snapshot_seq"], 29, 29),
        "sealed source snapshot disagrees with the eligible v29 cut",
    )
    frontier, decided = _v29_schedule_cut(raw)
    require(
        (frontier, decided) == (identity["frontier"], identity["decided"]),
        "source scheduler facts differ from the sealed cut",
    )
    consumed = {(job, at) for job, at in decided}
    rows = raw["oracle"]
    require(
        set(identity["jobs"]) <= set(rows["jobs"]),
        "source lacks configured jobs",
    )
    for name in identity["jobs"]:
        rows["jobs"][name]["schedule"] = {
            "boundary": frontier,
            "inclusive": (name, frontier) not in consumed,
            "pending": None,
            "halt": None,
        }
    rows["schedule_seq"] = 0
    rows["schedule_floor"] = None
    raw["position"] = {"last_at": raw["position"]["last_at"]}
    raw["state_version"] = TARGET_STATE
    if identity.get("native"):
        opened = raw["open"]
        carried = {
            (entry["job"], entry["run_number"])
            for kind in ("attempts", "pending", "plans")
            for entry in opened[kind]
        }
        raw["runs"] = {
            job: windows
            for job, entries in raw["runs"].items()
            if (windows := [entry for entry in entries if (job, entry["run"]) in carried])
        }
        if identity["watch_changes"]:
            opened["watch_changes"] = dict(identity["watch_changes"])
    else:
        raw["runs"] = {}
    return raw, hashlib.sha256(data).hexdigest()


def verified_conversion(
    root: Path, backup: Path, identity: Json, archive_digest: str, *, pending: str | None = None
) -> Json:
    from dsl41.runner_archive import _check_layout
    from dsl41.runner_journal import read_snapshot
    from dsl41.runner_startup import _inspect_store

    live = root / "engine.db"
    cut = identity["snapshot_seq"]
    require(
        check_pair(root) == (pending or str(TARGET_STATE), TARGET_LAYOUT),
        "converted pair disagrees",
    )
    with _inspect_store(live) as store:
        decoded = read_snapshot(store, where=str(live))
        require(
            decoded is not None and decoded.seq == cut,
            "target did not decode the sealed cut",
        )
    with inspect(live) as db, inspect(backup / "engine.db") as old:
        for sql in (
            "SELECT * FROM configs ORDER BY rev",
            "SELECT * FROM transitions_history ORDER BY first_seq, history",
            "SELECT seq FROM sqlite_sequence WHERE name = 'journal'",
            "SELECT * FROM meta WHERE key <> 'state_version' ORDER BY key",
            f"SELECT * FROM journal WHERE seq >= {cut} ORDER BY seq",
        ):
            require(
                db.execute(sql).fetchall() == old.execute(sql).fetchall(),
                f"live facts changed: {sql}",
            )
        require(
            db.execute("SELECT MIN(seq), MAX(seq) FROM journal").fetchone()
            == (cut, identity["last_source_seq"]),
            "live anchor bounds",
        )
        require(
            not db.execute("SELECT request_id FROM journal WHERE kind = 'decision'").fetchall(),
            "old retry receipts remain in the active journal",
        )
        expected, _ = prepare_snapshot(backup, identity)
        actual = json.loads(db.execute("SELECT data FROM snapshots").fetchone()[0])
        require(actual == expected, "converted snapshot disagrees with v29 mapping")
        integrity(db)
    verify_handoff(root, identity, archive_digest)
    with inspect(root / "archive.db") as db:
        _check_layout(db, root / "archive.db")
    return {
        "target_decoder": TARGET_STATE,
        "snapshot": cut,
        "archive_lineage": archive_lineage(root, backup, identity),
    }


if __name__ == "__main__":
    from dsl41.runner_clock import EngineError
    from dsl41.runner_ledger import STATE_MACHINE_VERSION

    try:
        require(STATE_MACHINE_VERSION == 29, "worker requires installed v29")
        action, root, *arguments = sys.argv[1:]
        if action in ("check", "check-native"):
            result = check(Path(root), native=action == "check-native")
        elif action == "catch-up":
            backup, fd = arguments
            result = capture_archive(Path(root), live=Path(backup), fence=int(fd))
        else:
            raise ValueError(f"unknown v29 worker action {action!r}")
    except (EngineError, RuntimeError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result))
