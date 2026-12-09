"""Select the installed runtime's offline run-root upgrade."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path

from dsl41.main_config import load_host
from dsl41.runner_archive import ArchiveStopped, _check_layout, _mode_refusal
from dsl41.runner_config import load_settings
from dsl41.runner_journal import STORE_NAME, load_configuration
from dsl41.runner_ledger import STATE_MACHINE_VERSION
from dsl41.runner_startup import (
    _check_journaled,
    _check_root_id,
    _inspect_store,
    _read_stored,
    refuse_old_root,
)
from dsl41.runner_store import StoreError

from . import storage as store
from .cli import V29, V30, Site, _convert, _restore_sibling, identify
from .storage import Json

V29_PIN = "239766f3774feeb7425912a9f5fb7609c075e04c35e036e0745195654d065474"
SIDECARS = ("-wal", "-shm", "-journal")


@contextmanager
def _read_fence(path: Path) -> Generator[int | None, None, None]:
    if os.path.lexists(path):
        with store.lock(path) as fd:
            yield fd
    else:
        yield None
        store.require(not os.path.lexists(path), f"{path} appeared during inspection; retry")


def _fresh(root: Path, state: Path) -> None:
    configured = load_settings(root, create=False).archive_file(root)
    archives = {root / "archive.db"}
    if configured is not None and configured.is_relative_to(root):
        archives.add(configured)
    artifacts = (
        state,
        _restore_sibling(root),
        root / "control.sock",
        *sorted(archives),
        *(
            Path(f"{db}{suffix}")
            for db in (root / STORE_NAME, *sorted(archives))
            for suffix in SIDECARS
        ),
    )
    for artifact in artifacts:
        store.require(
            not os.path.lexists(artifact), f"{root}: no {STORE_NAME}, but found {artifact}"
        )
    leader = root / "leader.lock"
    store.require(
        not leader.exists() or leader.stat().st_size == 0,
        f"{root}: no {STORE_NAME}, but leader.lock records a prior start",
    )
    for name in ("runs", "plans"):
        path = root / name
        if os.path.lexists(path):
            store.require(
                path.is_dir() and not path.is_symlink() and not any(path.iterdir()),
                f"{root}: no {STORE_NAME}, but found {path} evidence",
            )


def _current_archive(root: Path) -> None:
    configured = load_settings(root, create=False).archive_file(root)
    if configured is None:
        return
    archive = configured.resolve()
    with _read_fence(Path(f"{archive}.lock")):
        if not archive.exists():
            store.require(
                not any(os.path.lexists(f"{archive}{suffix}") for suffix in SIDECARS),
                f"{archive}: archive database missing beside SQLite sidecars",
            )
            return
        mode = archive.stat()
        store.require(
            stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1,
            f"{archive}: expected a regular archive file with one link",
        )
        if refusal := _mode_refusal(archive):
            raise RuntimeError(refusal)
        if mode.st_size == 0:
            store.require(
                not any(os.path.lexists(f"{archive}{suffix}") for suffix in SIDECARS),
                f"{archive}: empty archive beside SQLite sidecars",
            )
            return
        wal = Path(f"{archive}-wal")
        rollback = Path(f"{archive}-journal")
        has_recovery = any(path.exists() and path.stat().st_size for path in (wal, rollback))
        opening = (
            store.inspect(archive)
            if has_recovery
            else closing(sqlite3.connect(f"{archive.as_uri()}?mode=ro&immutable=1", uri=True))
        )
        with opening as db:
            try:
                _check_layout(db, archive)
            except ArchiveStopped as exc:
                raise RuntimeError(str(exc)) from exc


def _live_meta(live: Path) -> dict[str, str]:
    try:
        with _inspect_store(live) as journal:
            meta = journal.meta()
            version = meta.get("state_version")
            if version == str(STATE_MACHINE_VERSION):
                _check_root_id(meta, live)
                _check_journaled(journal, live)
                rev = _read_stored(journal, live).rev
                load_configuration(journal, rev, where=str(live))
            return meta
    except StoreError as exc:
        raise RuntimeError(f"{live}: cannot inspect live store: {exc}") from exc


def _workspace(root: Path, work: Path, meta: dict[str, str], *, started: bool) -> None:
    owner = {"root": str(root), "root_id": meta["root_id"], "baseline_id": meta["baseline_id"]}
    if not os.path.lexists(work) and not started:
        with tempfile.TemporaryDirectory(prefix=f"{work.name}.", dir=root) as directory:
            stage = Path(directory) / "work"
            stage.mkdir(mode=0o700)
            store.persist(stage / "root.json", owner)
            stage.rename(work)
        store.sync_dir(root)
    store.require(os.path.lexists(work), f"{work}: pending upgrade work directory missing")
    folder = work.lstat()
    store.require(
        stat.S_ISDIR(folder.st_mode)
        and folder.st_uid == os.geteuid()
        and stat.S_IMODE(folder.st_mode) == 0o700
        and folder.st_dev == root.stat().st_dev,
        f"{work}: expected the service account's private upgrade directory",
    )
    receipt = work / "root.json"
    found = receipt.lstat()
    store.require(
        stat.S_ISREG(found.st_mode)
        and found.st_uid == os.geteuid()
        and found.st_nlink == 1
        and stat.S_IMODE(found.st_mode) == 0o600
        and store.json_file(receipt) == owner,
        f"{work}: upgrade directory belongs to a different root",
    )


def _legacy(config: Path, root: Path, work: Path, leader: int, meta: dict[str, str]) -> Json:
    archive = store.archive_path(root)
    with store.lock(Path(f"{archive}.lock")) as archive_fd:
        pair = store.check_pair(root)
        version = meta["state_version"]
        started = version.startswith(store.PENDING_STATE_PREFIX)
        store.require(
            pair == V29 or (started and pair[0] == version and pair[1] in (V29[1], V30[1])),
            f"invalid database pair {pair}; resume any managed conversion with its original site",
        )
        store.require(
            meta.get("root_id") and meta.get("baseline_id"), "source has no durable identity"
        )
        _workspace(root, work, meta, started=started)
        cut = (
            version.removeprefix(store.PENDING_STATE_PREFIX)
            if started
            else store.inventory_digest(store.manifest(root, exclude_offline=True))
        )
        store.require(re.fullmatch(r"[0-9a-f]{64}", cut), "invalid pending upgrade source cut")
        state = work / cut
        if started:
            store.require((state / "source.json").is_file(), "pending upgrade has no source seal")
        prefix = Path(sys.prefix).resolve()
        new = Path(sys.executable)
        runtime = identify(new)
        site = Site(
            config=config,
            root=root,
            state=state,
            old=prefix.parent / "v29-build/bin/python",
            new=new,
            migr8=prefix.parent / "migr8-33c5d4e/bin/python",
            old_digest=V29_PIN,
            new_digest=runtime["digest"],
            hold_jobs=(),
            force_watchers=(),
        )
        result = _convert(
            site, pair, archive_fd, (leader, archive_fd), pending=store.PENDING_STATE_PREFIX + cut
        )
        return {
            "status": "upgraded",
            "root": str(root),
            "backup": str(site.path("backup")),
            **result,
        }


def upgrade(config: Path) -> Json:
    root = Path(load_host(config).run_root)
    store.require(
        root.resolve() == root and root != root.parent, f"{root}: expected a canonical run root"
    )
    store.require(not os.path.lexists(root) or root.is_dir(), f"{root}: expected a run directory")
    state = root / store.OFFLINE_STATE_DIR
    live = root / STORE_NAME
    with _read_fence(root / "leader.lock") as leader:
        refuse_old_root(root)
        if not os.path.lexists(live):
            _fresh(root, state)
            return {"status": "fresh root", "root": str(root)}
        mode = live.lstat()
        store.require(
            stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1,
            f"{live}: expected a regular live store with one link",
        )
        meta = _live_meta(live)
        version = meta.get("state_version")
        if version == str(STATE_MACHINE_VERSION):
            _current_archive(root)
            return {
                "status": "already current",
                "root": str(root),
                "state_version": STATE_MACHINE_VERSION,
            }
        store.require(
            STATE_MACHINE_VERSION == store.TARGET_STATE
            and version is not None
            and (version == V29[0] or version.startswith(store.PENDING_STATE_PREFIX)),
            f"{live}: state version {version!r}; this build cannot upgrade it",
        )
        if leader is None:
            raise RuntimeError(
                f"{root}: native leader.lock is missing; restore the stopped run root"
            )
        return _legacy(config, root, state, leader, meta)
