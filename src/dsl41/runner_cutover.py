"""The conversion of a stopped state-29 store to state 30 at the engine's start (DL-601).

A release converts the root of the state before it at its own start, from that state's last
snapshot. It never replays that state's records: they stay as history. `cutover` checks the
precondition on what the store gives and maps the last snapshot's document with `convert`;
its result is written to the start's private copy and then, in one transaction, to the real
store (`SqliteStore.cut_over`, `runner_startup._inspect_store`).

The precondition, each item refused by number with its remedy:

1. `meta.state_version` is 29, and the last snapshot row and its document say 29.
2. The last two records are `clean_shutdown` at the snapshot's seq and the snapshot marker at
   the next seq, which is the store's last seq.
3. `frontiers.applied_index` equals `frontiers.committed_index`.
4. The snapshot's `config_rev` is the store's current configuration rev.
5. No update is open: the document's top-level `update` is null (a missing key is item 1).
6. Every open attempt belongs to a file-watch job of that configuration.
7. `position.frontier` is a naive timestamp, as state 29 writes it; `position` has no key
   beyond `last_at`, `frontier` and `ticks`; `position.ticks` is absent, null or a list of
   `[job, timestamp]` pairs, each timestamp naive.
8. Every job of that configuration has a row in `oracle.jobs`.
9. No state-30 field is present: `oracle.schedule_seq`, `oracle.schedule_floor`, a job's
   `schedule`.

Items 2 to 6 are a state 29 did not stop cleanly in: the release that wrote the root starts and
stops it once. Items 1 and 7 to 9 are a store that does not read as a state-29 root: the
operator restores a known-good copy.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from itertools import islice
from typing import Any, Final

from dsl41.canon import CanonError, canonical_bytes, decode
from dsl41.runner_clock import EngineError
from dsl41.runner_journal import (
    CONTENT_FAULTS,
    check_root_ir_version,
    decode_snapshot,
    load_configuration,
)
from dsl41.runner_store import Cutover, Record, Store

#: The state this module converts from, and the state it converts to (DL-601).
SOURCE_STATE: Final = 29
TARGET_STATE: Final = 30

#: What each precondition item checks, as its refusal names it.
ITEMS: Final[Mapping[int, str]] = {
    1: "the store reads as state 29",
    2: "the store ends with a clean stop",
    3: "every admitted input is applied",
    4: "the snapshot's configuration is the store's current one",
    5: "no update is open",
    6: "every open attempt is a file watch",
    7: "the scheduler position reads",
    8: "every configured job has a row",
    9: "no state-30 field is present",
}

#: The remedy of items 2 to 6, and of items 1 and 7 to 9 (DL-601).
RESTART_REMEDY: Final = (
    "Start and stop it once with the release that wrote it, then start this release again"
)
RESTORE_REMEDY: Final = "Restore a known-good copy of the root"

_POSITION_KEYS: Final = frozenset({"last_at", "frontier", "ticks"})


class CutoverRefused(EngineError):
    """A state-29 store that fails precondition `item`: the text names the store, the item and
    the fault, says the root is unchanged, and gives the item's remedy (DL-601)."""

    def __init__(self, where: str, item: int, detail: str) -> None:
        remedy = RESTART_REMEDY if 2 <= item <= 6 else RESTORE_REMEDY
        super().__init__(
            f"{where}: state {SOURCE_STATE} is not converted to {TARGET_STATE}: precondition"
            f" {item} ({ITEMS[item]}) fails: {detail}. The root is unchanged. {remedy}"
            " (DL-601)"
        )
        self.item = item


def convert(document: Mapping[str, Any], jobs: Iterable[str]) -> dict[str, Any]:
    """The state-30 document of a state-29 snapshot document that meets the precondition, for
    the jobs of its configuration (DL-601). Each job's schedule starts at the old frontier,
    inclusive unless the old `position.ticks` lists the job at it; the frontier and the ticks
    are dropped; nothing else changes. The input is not changed."""
    converted = copy.deepcopy(dict(document))
    position = converted["position"]
    frontier = _stamp(position["frontier"])
    decided = {(job, _stamp(at)) for job, at in position.get("ticks") or ()}
    oracle = converted["oracle"]
    for name in jobs:
        oracle["jobs"][name]["schedule"] = {
            "boundary": frontier,
            "inclusive": (name, frontier) not in decided,
            "pending": None,
            "halt": None,
        }
    oracle["schedule_seq"] = 0
    oracle["schedule_floor"] = None
    converted["position"] = {"last_at": position["last_at"]}
    converted["state_version"] = TARGET_STATE
    return converted


def read_cutover(store: Store, *, where: str) -> Cutover:
    """The conversion of `store`, whose `meta.state_version` is 29, read from it and checked
    (`cutover`). A root at an IR-F this build does not read is refused first, as every start
    refuses it (DL-561)."""
    check_root_ir_version(store, where=where)
    try:
        snapshot = store.latest_snapshot()
    except ValueError as exc:  # text where the store keeps bytes, or a label not an integer
        raise CutoverRefused(where, 1, f"the last snapshot row does not read: {exc}") from exc
    if snapshot is None:
        raise CutoverRefused(where, 2, "the store holds no snapshot")
    try:
        last = list(islice(store.read_from(snapshot.seq - 1), 3))
    except CanonError as exc:
        raise CutoverRefused(where, 2, f"a record after the snapshot does not read: {exc}") from exc
    rev = store.current_config_rev()
    try:
        catalog = load_configuration(store, rev, where=where).catalog
    except EngineError as exc:
        raise CutoverRefused(where, 1, f"configuration rev {rev} does not read: {exc}") from exc
    return cutover(
        store.meta(),
        seq=snapshot.seq,
        state_version=snapshot.state_version,
        data=snapshot.data,
        last=last,
        last_seq=store.last_seq(),
        config_rev=rev,
        jobs={name: job.job_type for name, job in catalog.jobs.items()},
        where=where,
    )


def cutover(
    meta: Mapping[str, str],
    *,
    seq: int,
    state_version: int,
    data: bytes,
    last: Sequence[tuple[int, Record]],
    last_seq: int,
    config_rev: int,
    jobs: Mapping[str, str],
    where: str,
) -> Cutover:
    """Check the precondition in item order on what the store gives, then convert: `meta`, the
    last snapshot row (`seq`, `state_version`, `data`), the records from the snapshot's seq on
    (`last`), the store's `last_seq` and current `config_rev`, and the job types of that
    configuration by job name. The result is read back as every snapshot is
    (`decode_snapshot`) before it is returned (DL-601)."""
    if meta.get("state_version") != str(SOURCE_STATE) or state_version != SOURCE_STATE:
        raise CutoverRefused(
            where,
            1,
            f"meta says state {meta.get('state_version')}, the snapshot row at seq {seq} says"
            f" {state_version}",
        )
    try:
        document = decode(data)
    except CanonError as exc:
        raise CutoverRefused(where, 1, f"the snapshot at seq {seq} does not read: {exc}") from exc
    if not isinstance(document, dict) or document.get("state_version") != SOURCE_STATE:
        found = document.get("state_version") if isinstance(document, dict) else document
        raise CutoverRefused(where, 1, f"the snapshot document says state {found!r}")
    if "update" not in document:
        raise CutoverRefused(where, 1, "the snapshot document has no update field")
    oracle = _part(document, "oracle", where)
    rows = _part(oracle, "jobs", where)
    opened = _part(document, "open", where)
    _check_clean_stop(seq, last, last_seq, where)
    frontiers = _part(document, "frontiers", where)
    applied, committed = frontiers.get("applied_index"), frontiers.get("committed_index")
    if applied != committed:
        raise CutoverRefused(
            where, 3, f"applied_index {applied!r} differs from committed_index {committed!r}"
        )
    if document.get("config_rev") != config_rev:
        raise CutoverRefused(
            where,
            4,
            f"the snapshot's config_rev is {document.get('config_rev')!r}, the store's current"
            f" rev is {config_rev}",
        )
    if document.get("update") is not None:
        raise CutoverRefused(where, 5, "the snapshot holds an open update")
    attempts = opened.get("attempts")
    if not isinstance(attempts, list):
        raise CutoverRefused(where, 1, "the snapshot's open.attempts is not a list")
    for attempt in attempts:
        job = attempt.get("job") if isinstance(attempt, dict) else None
        if not isinstance(job, str) or jobs.get(job) != "FW":
            raise CutoverRefused(where, 6, f"the open attempt of {job!r} is not a file watch's")
    _check_position(document.get("position"), where)
    missing = sorted(set(jobs) - set(rows))
    if missing:
        raise CutoverRefused(where, 8, f"oracle.jobs has no row for {', '.join(missing)}")
    found = [key for key in ("schedule_seq", "schedule_floor") if key in oracle]
    found += [
        f"jobs.{name}.schedule"
        for name, row in rows.items()
        if isinstance(row, dict) and "schedule" in row
    ]
    if found:
        raise CutoverRefused(where, 9, f"oracle holds {', '.join(found)}")
    try:
        converted = canonical_bytes(convert(document, jobs))
        decode_snapshot(seq, converted, where=where)
    except CONTENT_FAULTS as exc:
        raise CutoverRefused(
            where, 1, f"the converted snapshot at seq {seq} does not read: {exc}"
        ) from exc
    return Cutover(
        seq=seq,
        source_digest=hashlib.sha256(data).hexdigest(),
        data=converted,
        cut=last_seq,
        source=SOURCE_STATE,
        target=TARGET_STATE,
    )


def _part(document: Mapping[str, Any], key: str, where: str) -> dict[str, Any]:
    """A part of the document the precondition reads, which is an object in state 29."""
    part = document.get(key)
    if not isinstance(part, dict):
        raise CutoverRefused(where, 1, f"the snapshot's {key} is not an object")
    return part


def _check_clean_stop(
    seq: int, last: Sequence[tuple[int, Record]], last_seq: int, where: str
) -> None:
    """Item 2: `clean_shutdown` at `seq`, then the snapshot marker of `seq` at the last seq."""
    clean = (
        len(last) == 2
        and last[0][0] == seq
        and last[0][1].kind == "engine"
        and last[0][1].payload.get("event") == "clean_shutdown"
        and last[1][0] == seq + 1 == last_seq
        and last[1][1].kind == "engine"
        and last[1][1].payload.get("event") == "snapshot"
        and last[1][1].payload.get("seq") == seq
    )
    if not clean:
        raise CutoverRefused(
            where,
            2,
            f"the records from seq {seq} are not its clean_shutdown and the snapshot marker"
            f" that ends the store at seq {last_seq}",
        )


def _check_position(position: object, where: str) -> None:
    """Item 7: the state-29 scheduler position, which the conversion reads."""
    if not isinstance(position, dict) or not position.keys() <= _POSITION_KEYS:
        raise CutoverRefused(where, 7, f"position is {position!r}")
    if not _is_stamp(position.get("frontier")):
        raise CutoverRefused(where, 7, f"position.frontier is {position.get('frontier')!r}")
    ticks = position.get("ticks")
    if ticks is not None and not (
        isinstance(ticks, list)
        and all(
            isinstance(tick, list)
            and len(tick) == 2
            and isinstance(tick[0], str)
            and _is_stamp(tick[1])
            for tick in ticks
        )
    ):
        raise CutoverRefused(where, 7, f"position.ticks is {ticks!r}")


def _is_stamp(value: object) -> bool:
    """A naive timestamp, with no UTC offset, as state 29 writes one (DL-601)."""
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    return stamp.tzinfo is None


def _stamp(value: str) -> str:
    """A state-29 timestamp in the form state 30 writes."""
    return datetime.fromisoformat(value).isoformat()
