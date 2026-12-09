"""PR-34 / PR-34a: the FW watch is evidence, not memory (period-model ss2.2,
DL-129).

The adapter's progress -- last observed size and stable-poll count -- decides
when a watch completes, and a restart used to reset both. Draft 4 carried them
in a local variable fed by unjournaled `os.stat` calls, so an audit replaying
the START input could not derive whether the seal should say
`previous_size=10`, `null`, or a completed watch. So the watch gets an
append-only spool: a `start` line on dispatch, then one line per poll,
fsynced, INCLUDING polls that changed nothing.

The two timestamps `next_poll_at` is made of are asserted DIRECTLY here, off
the log, not through the helper that computes them (ss2.2's obligation).

The anchor-fence re-check per poll and the ss6 seal barrier are a later unit's
and are deliberately absent.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dsl41.canon import ARTIFACT_FORMAT_VERSION, canonical_bytes, decode
from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import WATCH_LOG, FileWatcherAdapter, read_watch_log
from dsl41.runner_clock import EngineError, VirtualClock
from dsl41.runner_journal import read_journal, read_records
from dsl41.runner_startup import resume_run, start_run

T0 = datetime(2026, 7, 1, 8, 0)


def _catalog(watch_file: Path, *, min_size: int = 5, interval: int = 60):
    return lower_source(
        f"insert_job: w\njob_type: f\nwatch_file: {watch_file}\n"
        f"watch_interval: {interval}\nwatch_file_min_size: {min_size}\n"
    )


def _log_path(run_root: Path, run_number: int = 1) -> Path:
    return run_root / "runs" / f"w.{run_number}" / "watch.jsonl"


def _lines(run_root: Path, run_number: int = 1) -> list[dict]:
    """Every durable line, decoded through the ss3.2 reader (so a line this
    project could not canonicalize would fail here first)."""
    raw = _log_path(run_root, run_number).read_bytes()
    return [decode(line) for line in raw.split(b"\n") if line]  # type: ignore[misc]


def _start_engine(catalog, run_root: Path, clock: VirtualClock):
    engine = start_run(catalog, run_root, clock=clock, adapters={"FW": FileWatcherAdapter()})
    engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
    return engine


async def _close(engine) -> None:
    await engine.shutdown()
    if engine.journal is not None:
        engine.journal.close()


def _journal_records(run_root: Path) -> list[dict]:
    return read_journal(run_root)


def _crash_before_the_completion(run_root: Path) -> None:
    """The crash at the window between w's completing poll and its STATUS input: every record
    from w's `outcome` on is gone, as an engine that died before appending it leaves the
    store."""
    from store_surgery import delete, rows

    [cut] = [seq for seq, kind, body in rows(run_root) if kind == "outcome" and body["job"] == "w"]
    delete(run_root, lambda seq, kind, body: seq >= cut)


def _spawn_effect(records: list[dict]) -> dict:
    """The `dispatch` record of w's start, which binds its run_id (DL-118)."""
    for record in records:
        if record.get("rec") == "dispatch" and record["job"] == "w":
            return record
    raise AssertionError("no dispatch record for w in the journal")


# ------------------------------------------------------------- the poll phase


def test_pr34_next_poll_at_is_start_at_then_poll_at_plus_interval(tmp_path: Path) -> None:
    """ss2.2, exactly: after `start` and no poll line, `start.at` -- the first
    poll is immediate; after a poll line, `poll.at + interval`. Draft 8
    derived the first poll from the STARTING row's `status_at`, which for a
    SPAWN pending on a passive host precedes actual dispatch by hours."""
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _start_engine(_catalog(tmp_path / "watched"), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)  # dispatch + the immediate poll
        lines = _lines(run_root)
        assert [r["kind"] for r in lines] == ["start", "poll"]
        assert lines[0]["at"] == T0.isoformat(timespec="microseconds")
        assert lines[1]["at"] == lines[0]["at"], "the first poll is at start.at"

        await engine.run_until_quiescent(T0 + timedelta(seconds=90))
        lines = _lines(run_root)
        assert len(lines) == 3
        assert lines[2]["at"] == (T0 + timedelta(seconds=60)).isoformat(timespec="microseconds")
        await _close(engine)

    asyncio.run(scenario())


def test_pr34_a_line_lands_for_every_poll_including_the_ones_that_changed_nothing(
    tmp_path: Path,
) -> None:
    """The ss6 poll-phase table, as a log. Absence, below-min and no-change
    polls all append -- a spool that only recorded transitions would be one
    audit could not use to reproduce `next_poll_at`, which moves on every
    poll."""
    watch_file = tmp_path / "watched"
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _start_engine(_catalog(watch_file), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0 + timedelta(seconds=30))  # absent
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # absent again
        watch_file.write_bytes(b"ab")  # present, below min_size
        await engine.run_until_quiescent(T0 + timedelta(seconds=150))
        watch_file.write_bytes(b"abcdef")  # qualifies: first such poll
        await engine.run_until_quiescent(T0 + timedelta(seconds=210))
        watch_file.write_bytes(b"abcdefgh")  # grew: the stability count resets
        await engine.run_until_quiescent(T0 + timedelta(seconds=270))
        await engine.run_until_quiescent(T0 + timedelta(seconds=330))  # same size
        assert engine.oracle.store.job["w"].status == "SUCCESS"

        polls = [r for r in _lines(run_root) if r["kind"] == "poll"]
        assert [(r["exists"], r["size"], r["qualifying"], r["stable_polls"]) for r in polls] == [
            (False, None, False, 0),  # +0    absent
            (False, None, False, 0),  # +60   absent, and still recorded
            (True, 2, False, 0),  # +120  present, below min_size
            (True, 6, True, 1),  # +180  qualifies
            (True, 8, True, 1),  # +240  grew: back to one qualifying poll
            (True, 8, True, 2),  # +300  stable: the watch is over
        ]
        await _close(engine)

    asyncio.run(scenario())


def test_pr34_the_start_line_is_the_first_durable_act_and_carries_the_effects_run_id(
    tmp_path: Path,
) -> None:
    """A dispatched watch always has `watch_seq >= 1` (a watch not yet
    dispatched is a `pending_spawn`, not an `fw_watch`), and the identity on
    the line is the one the `dispatch` record bound -- one key through the WAL
    and the spool (DL-118)."""
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _start_engine(_catalog(tmp_path / "watched"), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(scenario())
    lines = _lines(run_root)
    assert lines[0]["kind"] == "start"
    effect = _spawn_effect(_journal_records(run_root))
    assert lines[0]["run_id"] == effect["run_id"]
    assert all(r["run_id"] == effect["run_id"] for r in lines)
    fold = read_watch_log(run_root / "runs" / "w.1")
    assert fold is not None and fold.watch_seq == len(lines) and fold.run_id == effect["run_id"]


def test_pr34_a_completing_poll_ends_the_watch_at_that_poll(tmp_path: Path) -> None:
    """No restart in between: the completing observation is the line that
    carries `stable_polls: 2`, and the job's completion is that same poll."""
    watch_file = tmp_path / "watched"
    watch_file.write_bytes(b"abcdef")
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _start_engine(_catalog(watch_file), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        assert engine.oracle.store.job["w"].status == "RUNNING"
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)

    asyncio.run(scenario())
    lines = _lines(run_root)
    assert lines[-1]["stable_polls"] == 2
    assert lines[-1]["at"] == (T0 + timedelta(seconds=60)).isoformat(timespec="microseconds")
    fold = read_watch_log(run_root / "runs" / "w.1")
    assert fold is not None and fold.complete


def test_pr34_a_restart_between_the_two_qualifying_polls_completes_the_same_watch(
    tmp_path: Path,
) -> None:
    """The same completion with a restart in between (PR-34): the resumed
    watch reconstructs progress from the log, so the second qualifying poll
    still completes it -- and the log is one story, with ONE start line and
    the next poll where the last one said it would be."""
    watch_file = tmp_path / "watched"
    watch_file.write_bytes(b"abcdef")
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = _start_engine(_catalog(watch_file), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)  # one qualifying poll, stable=1
        assert engine.oracle.store.job["w"].status == "RUNNING"
        await _close(engine)

    asyncio.run(first())
    before = _lines(run_root)
    assert [r["kind"] for r in before] == ["start", "poll"]
    assert before[1]["stable_polls"] == 1

    async def second() -> None:
        engine = await resume_run(
            _catalog(watch_file),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        assert engine.oracle.store.job["w"].status == "RUNNING"
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)

    asyncio.run(second())
    after = _lines(run_root)
    assert [r["kind"] for r in after].count("start") == 1, "a resume appends no second start"
    assert after[: len(before)] == before, "the log is append-only"
    assert after[-1]["stable_polls"] == 2
    assert after[-1]["at"] == (T0 + timedelta(seconds=60)).isoformat(timespec="microseconds")


def test_fw_exact_path_appearing_while_the_engine_is_down_completes_on_resume(
    tmp_path: Path,
) -> None:
    """DL-129: an exact-path watch resumes polling a file that arrived during downtime."""
    watch_file = tmp_path / "watched"
    run_root = tmp_path / "run"
    catalog = _catalog_no_min_size(watch_file)

    async def scenario() -> None:
        engine = _start_engine(catalog, run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        assert engine.oracle.store.job["w"].status == "RUNNING"
        assert _lines(run_root)[-1]["exists"] is False
        await _close(engine)
        before = _log_path(run_root).read_bytes()
        watch_file.write_bytes(b"abcdef")

        engine = await resume_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=60))
        assert engine.oracle.store.job["w"].status == "RUNNING"
        assert _lines(run_root)[-1]["stable_polls"] == 1
        await engine.run_until_quiescent(T0 + timedelta(seconds=120))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        assert engine.oracle.store.job["w"].exit_code == 0
        await _close(engine)

        assert _log_path(run_root).read_bytes().startswith(before)
        lines = _lines(run_root)
        assert [r["kind"] for r in lines].count("start") == 1
        assert lines[-1]["stable_polls"] == 2
        assert lines[-1]["at"] == (T0 + timedelta(seconds=120)).isoformat(timespec="microseconds")
        dispatches = [
            r for r in _journal_records(run_root) if r["rec"] == "dispatch" and r["job"] == "w"
        ]
        assert len(dispatches) == 1
        assert all(r["run_id"] == dispatches[0]["run_id"] for r in lines)

    asyncio.run(scenario())


def test_pr34_a_torn_final_line_truncates_on_open(tmp_path: Path) -> None:
    """The WAL's rule, applied to the spool: a crash mid-append leaves a
    prefix, the reader drops it, and the bytes must agree with that reading
    before the next line lands -- appended straight after the fragment, the
    two become one corrupt interior line and every later read raises."""
    watch_file = tmp_path / "watched"
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = _start_engine(_catalog(watch_file), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(first())
    whole = _lines(run_root)
    with _log_path(run_root).open("ab") as f:
        f.write(b'{"artifact_format_version":1,"at":"2026-07-01T08:01:0')  # torn append

    fold = read_watch_log(run_root / "runs" / "w.1")  # the fold already ignores it
    assert fold is not None and fold.watch_seq == len(whole)
    watch_file.write_bytes(b"abcdef")

    async def second() -> None:
        engine = await resume_run(
            _catalog(watch_file),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=200))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)

    asyncio.run(second())
    raw = _log_path(run_root).read_bytes()
    assert raw.endswith(b"\n") and b'"at":"2026-07-01T08:01:0\n' not in raw
    assert [r["kind"] for r in _lines(run_root)].count("start") == 1


# ------------------------------------------------- the ss11 ladder's FW rules


def test_pr34_a_start_line_resumes_the_watch_without_a_second_one(tmp_path: Path) -> None:
    """ss11's ladder: a dispatched watch whose run directory holds a `start` line carrying
    the dispatch record's run_id is resumed from that log. The adapter reconstructs its
    progress and appends no second `start` line, so the fold stays one watch."""
    watch_file = tmp_path / "watched"
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = _start_engine(_catalog(watch_file), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(first())
    effect = _spawn_effect(_journal_records(run_root))

    async def second() -> None:
        engine = await resume_run(
            _catalog(watch_file),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(second())
    lines = _lines(run_root)
    assert [r["kind"] for r in lines].count("start") == 1
    assert all(r["run_id"] == effect["run_id"] for r in lines)


@pytest.mark.parametrize("wildcard", [False, True])
def test_pr34a_a_completing_poll_then_a_crash_injects_the_completion_from_the_log(
    tmp_path: Path,
    wildcard: bool,
) -> None:
    """PR-34a. The sibling window: a completing poll is appended and the
    engine dies before the STATUS input is durable. Resume meets a log whose
    last line is a completing observation and a row still RUNNING, and the
    ladder injects the completion FROM THE LOG, exactly as it injects a CMD's
    from `status.json`. Re-polling would decide the watch again against a
    world that has moved on -- the file may be gone by then."""
    watch_file = tmp_path / "watched"
    watch_file.write_bytes(b"abcdef")
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = _start_engine(
            _catalog(tmp_path / "watch*" if wildcard else watch_file),
            run_root,
            VirtualClock(start=T0),
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)

    asyncio.run(first())
    completed = _lines(run_root)
    assert read_watch_log(_log_path(run_root).parent).complete

    _crash_before_the_completion(run_root)
    watch_file.unlink()  # the world moved on: a re-poll would never complete

    async def second():
        engine = await resume_run(
            _catalog(tmp_path / "watch*" if wildcard else watch_file),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=400))
        status = engine.oracle.store.job["w"].status
        await _close(engine)
        return status

    assert asyncio.run(second()) == "SUCCESS"
    assert _lines(run_root) == completed, "the injection re-polls nothing"
    sources = [
        r.get("source")
        for r in _journal_records(run_root)
        if r.get("rec") == "input" and r.get("kind") == "STATUS"
    ]
    assert sources == ["reconcile"]


def _catalog_no_min_size(watch_file: Path, *, interval: int = 60):
    return lower_source(
        f"insert_job: w\njob_type: f\nwatch_file: {watch_file}\nwatch_interval: {interval}\n"
    )


@pytest.mark.parametrize("wildcard", [False, True])
def test_dl258_an_immediate_qualifying_poll_then_a_crash_injects_from_the_log(
    tmp_path: Path,
    wildcard: bool,
) -> None:
    """DL-258's resume ladder: `fw-existence=immediate` with no
    watch_file_min_size completes on the run's FIRST poll when the file
    already exists then -- the vendor's narrow carve-out, never a LATER
    poll that happens to qualify (that falls back to the ordinary
    FW_STABLE_POLLS rule instead). So a crash between that first poll and
    the STATUS input must inject the SAME completion the live adapter would
    have returned, from a log with only one poll line -- the run's first,
    which already qualifies."""
    watch_file = tmp_path / "watched"
    watch_file.write_bytes(b"abcdef")  # present before the job even starts
    run_root = tmp_path / "run"
    catalog = _catalog_no_min_size(tmp_path / "watch*" if wildcard else watch_file)

    async def first() -> None:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence="immediate")},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
        await engine.run_until_quiescent(T0)  # the run's first poll alone completes it
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)

    asyncio.run(first())
    completed = _lines(run_root)
    assert (
        read_watch_log(_log_path(run_root).parent).stable_polls == 1
    )  # one poll, not FW_STABLE_POLLS's two
    assert read_watch_log(_log_path(run_root).parent).qualifying is True

    _crash_before_the_completion(run_root)
    watch_file.unlink()  # the world moved on: a re-poll would never complete

    async def second():
        engine = await resume_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence="immediate")},
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=400))
        status = engine.oracle.store.job["w"].status
        await _close(engine)
        return status

    assert asyncio.run(second()) == "SUCCESS"
    assert _lines(run_root) == completed, "the injection re-polls nothing"


def test_pr34_a_run_directory_with_no_log_is_re_dispatched_under_the_bound_id(
    tmp_path: Path,
) -> None:
    """The one FW case with no log to reconstruct from: the directory was
    made and the crash landed before the `start` line. The re-dispatch writes
    no second `dispatch` record, so without the bound id riding along it would write
    `run_id: null` -- and the next resume would meet a spool naming no run
    while the WAL names one, which is the split DL-118 refuses."""
    run_root = tmp_path / "run"

    async def first() -> None:
        engine = _start_engine(_catalog(tmp_path / "watched"), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(first())
    effect = _spawn_effect(_journal_records(run_root))
    _log_path(run_root).unlink()  # the crash: the directory outlived its log

    async def second() -> None:
        engine = await resume_run(
            _catalog(tmp_path / "watched"),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(second())
    lines = _lines(run_root)
    assert lines[0]["kind"] == "start"
    assert lines[0]["run_id"] == effect["run_id"]


def test_pr34_a_complete_line_this_binary_cannot_read_is_refused_not_truncated(
    tmp_path: Path,
) -> None:
    """A torn line is a SYNTAX question. A whole line the §3.2 ingress refuses
    -- an `artifact_format_version` this binary does not implement (PR-08d) --
    is evidence a future binary wrote, and truncating it as "torn" would
    delete it. It refuses loudly and the bytes stay."""
    from dsl41.runner_clock import EngineError
    from dsl41.runner_adapters import repair_tail

    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = _start_engine(_catalog(tmp_path / "watched"), run_root, VirtualClock(start=T0))
        await engine.run_until_quiescent(T0)
        await _close(engine)

    asyncio.run(scenario())
    with _log_path(run_root).open("ab") as f:
        f.write(b'{"artifact_format_version":2,"at":"2026-07-01T08:01:00.000000","kind":"poll"}\n')
    before = _log_path(run_root).read_bytes()

    repair_tail(_log_path(run_root))  # the watch log ends on a line boundary first
    assert _log_path(run_root).read_bytes() == before

    try:
        read_watch_log(run_root / "runs" / "w.1")
    except EngineError as exc:
        assert "artifact_format_version 2" in str(exc)
    else:
        raise AssertionError("an unimplemented artifact version must refuse")


def test_pr34_a_poll_naming_another_run_never_completes_the_watch(tmp_path: Path) -> None:
    """DL-118 inside the fold: the start line names the run, and every later
    line must name the same one -- a completing poll carrying a stranger's
    run_id must refuse loudly, not complete this watch with someone else's
    observation. An unknown line kind refuses the same way: evidence the
    fold cannot hold is never silently skipped."""
    run_dir = tmp_path / "j.1"
    run_dir.mkdir()
    path = run_dir / WATCH_LOG
    start = {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "at": "2026-07-01T08:00:00.000000",
        "kind": "start",
        "run_id": "00000000-0000-4000-8000-000000000001",
    }
    foreign_poll = {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "at": "2026-07-01T08:01:00.000000",
        "exists": True,
        "kind": "poll",
        "qualifying": True,
        "run_id": "00000000-0000-4000-8000-000000000002",
        "size": 5,
        "stable_polls": 2,
    }
    path.write_bytes(canonical_bytes(start) + b"\n" + canonical_bytes(foreign_poll) + b"\n")
    with pytest.raises(EngineError, match="names run_id"):
        read_watch_log(run_dir)

    stranger_kind = {**foreign_poll, "run_id": start["run_id"], "kind": "checkpoint"}
    path.write_bytes(canonical_bytes(start) + b"\n" + canonical_bytes(stranger_kind) + b"\n")
    with pytest.raises(EngineError, match="checkpoint"):
        read_watch_log(run_dir)

    # and a first line that is not `start` is a foreign log, not an
    # undispatched watch -- None here would re-dispatch over it
    path.write_bytes(canonical_bytes({**foreign_poll, "run_id": start["run_id"]}) + b"\n")
    with pytest.raises(EngineError, match="not 'start'"):
        read_watch_log(run_dir)


def test_pr34_a_recorded_count_the_observations_cannot_derive_refuses(tmp_path: Path) -> None:
    """The completion state is derived, and the recorded count is checked
    against it: a forged `qualifying: false, stable_polls: 2` line would
    otherwise inject a SUCCESS from an observation that observed nothing."""
    run_dir = tmp_path / "j.1"
    run_dir.mkdir()
    rid = "00000000-0000-4000-8000-000000000001"
    start = {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "at": "2026-07-01T08:00:00.000000",
        "kind": "start",
        "run_id": rid,
    }
    forged = {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "at": "2026-07-01T08:01:00.000000",
        "exists": False,
        "kind": "poll",
        "qualifying": False,
        "run_id": rid,
        "size": None,
        "stable_polls": 2,
    }
    (run_dir / WATCH_LOG).write_bytes(
        canonical_bytes(start) + b"\n" + canonical_bytes(forged) + b"\n"
    )
    with pytest.raises(EngineError, match="derive 0"):
        read_watch_log(run_dir)


@pytest.mark.parametrize("sampled", [False, True])
def test_pr34_the_adapter_refuses_to_adopt_a_strangers_watch(tmp_path: Path, sampled: bool) -> None:
    """The window between the preflight and the adapter's own read: a log
    that appeared there naming another run must refuse at THIS read too --
    adopting it would poll a watch the WAL never dispatched."""
    from dsl41.ir import lower_source
    from dsl41.runner_adapters import AdapterContext

    catalog = lower_source("insert_job: j\njob_type: f\nwatch_file: /tmp/nope\nwatch_interval: 1\n")
    run_dir = tmp_path / "runs" / "j.1"
    run_dir.mkdir(parents=True)
    (run_dir / WATCH_LOG).write_bytes(
        canonical_bytes(
            {
                "artifact_format_version": ARTIFACT_FORMAT_VERSION,
                "at": "2026-07-01T08:00:00.000000",
                "kind": "start",
                "run_id": "00000000-0000-4000-8000-000000000bad",
            }
        )
        + b"\n"
    )
    if sampled:
        from dsl41.runner_adapters import append_watch_line

        append_watch_line(
            run_dir / WATCH_LOG, _sample(run_id="00000000-0000-4000-8000-000000000bad")
        )
    with (run_dir / WATCH_LOG).open("ab") as stream:
        stream.write(b'{"kind":')
    before = (run_dir / WATCH_LOG).read_bytes()
    ctx = AdapterContext(
        clock=VirtualClock(start=datetime(2026, 7, 1, 8, 0)),
        run_root=tmp_path,
        run_id="00000000-0000-4000-8000-000000000001",
    )

    async def scenario() -> None:
        with pytest.raises(EngineError, match="stranger's watch"):
            await FileWatcherAdapter().run(catalog.jobs["j"], 1, ctx)

    asyncio.run(scenario())

    assert (run_dir / WATCH_LOG).read_bytes() == before


def test_pr34_an_unversioned_line_is_unsupported_evidence(tmp_path: Path) -> None:
    """`decode` refuses a version it does not implement but passes an absent
    one; this reader requires it -- a versionless completing line must never
    inject a SUCCESS."""
    run_dir = tmp_path / "j.1"
    run_dir.mkdir()
    rid = "00000000-0000-4000-8000-000000000001"
    start = {"at": "2026-07-01T08:00:00.000000", "kind": "start", "run_id": rid}
    (run_dir / WATCH_LOG).write_bytes(canonical_bytes(start) + b"\n")
    with pytest.raises(EngineError, match="artifact_format_version"):
        read_watch_log(run_dir)


def test_resume_never_relaunches_a_watch_whose_row_a_box_start_reset(tmp_path: Path) -> None:
    """DL-242: recovery relaunches only a live row. The watcher is killed
    (TERMINATED, KILL applied) and held, then its box restarts: the reset
    makes the row INACTIVE at the SAME run number, so the old run's
    incomplete watch log matches it. Resume must not relaunch that run --
    the hold and the applied kill both say it is over -- and the row stays
    INACTIVE."""
    catalog = lower_source(
        "insert_job: b\njob_type: b\n\n"
        f"insert_job: w\njob_type: f\nbox_name: b\nwatch_file: {tmp_path / 'absent'}\n"
        "watch_interval: 60\nwatch_file_min_size: 5\n"
    )
    run_root = tmp_path / "run"

    def ev(kind: str, seconds: int) -> Event:
        job = "b" if kind == "STARTJOB" else "w"
        return Event(at=T0 + timedelta(seconds=seconds), kind=kind, payload={"job": job})  # type: ignore[arg-type]

    async def first() -> None:
        engine = start_run(
            catalog, run_root, clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        for seconds, kind in ((0, "STARTJOB"), (1, "KILLJOB"), (2, "ON_HOLD"), (3, "STARTJOB")):
            engine.inject(ev(kind, seconds))
            await engine.run_until_quiescent(T0 + timedelta(seconds=seconds))
        row = engine.oracle.store.job["w"]
        assert (row.status, row.run_number, row.on_hold) == ("INACTIVE", 1, True)
        assert engine.oracle.store.job["b"].status == "RUNNING"
        assert "w" not in engine.live_jobs()
        await _close(engine)

    asyncio.run(first())
    lines_before = _lines(run_root)

    async def second() -> None:
        engine = await resume_run(
            catalog, run_root, clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=200))
        assert "w" not in engine.live_jobs()
        assert engine.oracle.store.job["w"].status == "INACTIVE"
        await _close(engine)

    asyncio.run(second())
    assert _lines(run_root) == lines_before  # no poll from a relaunched watch


def test_a_watch_log_tail_is_repaired_before_the_next_append(tmp_path: Path) -> None:
    """A line is written in one call, so a crash mid-write leaves a prefix: a tail that parses
    lost only its newline and gets one; any other tail is cut at the last newline; a log that
    ends on a newline, or is empty or absent, is left alone."""
    from dsl41.runner_adapters import repair_tail

    log = tmp_path / "watch.jsonl"
    repair_tail(log)  # absent
    assert not log.exists()
    log.write_bytes(b"")
    repair_tail(log)
    assert log.read_bytes() == b""
    log.write_bytes(b'{"a": 1}\n{"b": 2}')
    repair_tail(log)
    assert log.read_bytes() == b'{"a": 1}\n{"b": 2}\n'
    log.write_bytes(b'{"a": 1}\n{"b": ')
    repair_tail(log)
    assert log.read_bytes() == b'{"a": 1}\n'


def _sample(*, at=T0, files=None, run_id="r"):
    return {
        "artifact_format_version": 1,
        "kind": "sample",
        "run_id": run_id,
        "at": at,
        "files": files
        if files is not None
        else [
            {"path": "/a.csv", "device": 1, "inode": 2, "size": 5, "mtime_ns": -10, "ctime_ns": 20}
        ],
    }


def _sample_log(tmp_path, records):
    start = {"artifact_format_version": 1, "kind": "start", "run_id": "r", "at": T0}
    (tmp_path / WATCH_LOG).write_bytes(
        b"".join(canonical_bytes(r) + b"\n" for r in [start, *records])
    )
    return read_watch_log(tmp_path)


@pytest.mark.parametrize("prefix", ["none", "empty_sample", "scalar"])
def test_watch_sample_mapping_and_legacy_prefix(tmp_path: Path, prefix: str) -> None:
    records = []
    if prefix == "empty_sample":
        records.append(_sample(files=[]))
    elif prefix == "scalar":
        records.append(
            {
                "artifact_format_version": 1,
                "kind": "poll",
                "at": T0,
                "run_id": "r",
                "exists": True,
                "size": 5,
                "qualifying": True,
                "stable_polls": 1,
            }
        )
    last_at = T0 + timedelta(seconds=60 * len(records))
    log = _sample_log(tmp_path, [*records, _sample(at=last_at)])
    assert log.run_id == "r" and log.start_at == T0 and log.last_at == last_at
    assert log.size is None and log.qualifying and not log.complete
    assert log.stable_polls == 1 and log.watch_seq == len(records) + 2
    assert log.pattern.polls == len(records) + 1 and log.pattern.stable == {"/a.csv": 1}
    assert log.pattern.previous["/a.csv"].mtime_ns == -10
    assert log.next_poll_at(60) == last_at + timedelta(seconds=60)
    assert (log.watch_seq == 2 and log.qualifying) == (prefix == "none")
    log = _sample_log(
        tmp_path, [*records, _sample(at=last_at), _sample(at=last_at + timedelta(seconds=60))]
    )
    assert log.complete and log.pattern.complete and log.stable_polls == 2


def test_watch_sample_unknown_fields_are_ignored(tmp_path: Path) -> None:
    base = _sample_log(tmp_path, [_sample()])
    sample = _sample()
    sample["future"] = {"optional": True}
    sample["files"][0]["future"] = 7
    assert _sample_log(tmp_path, [sample]) == base


def test_watch_scalar_poll_after_sample_refuses(tmp_path: Path) -> None:
    _sample_log(tmp_path, [_sample()])
    path = tmp_path / WATCH_LOG
    with path.open("ab") as stream:
        stream.write(
            canonical_bytes({"artifact_format_version": 1, "kind": "poll", "run_id": "r", "at": T0})
            + b"\n"
        )
    before = path.read_bytes()
    with pytest.raises(EngineError, match="kind 'poll'"):
        read_watch_log(tmp_path)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "existence, restart_at",
    [
        (existence, restart_at)
        for existence in ("stable", "immediate")
        for restart_at in ("empty", "sample", "replacement", "disappearance")
    ]
    + [("immediate", "start"), ("immediate", "start-before-payment")],
)
def test_fw_glob_waiting_restart_preserves_progress(
    tmp_path: Path, existence: str, restart_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = tmp_path / "a.csv"
    root = tmp_path / "run"
    catalog = _catalog(tmp_path / "*.csv", min_size=0)
    before_first_poll = restart_at in ("start", "start-before-payment")

    class BeforePayment(RuntimeError):
        pass

    def cut_before_owed(engine: Engine) -> None:
        assert engine.journal is not None
        [(attempt, plan)] = engine.journal.open.plans.items()
        [pending] = [item for _, _, item in engine._queue if item.step == (attempt, 0)]
        assert plan.plan == "complete" and pending.ev is not None and pending.ev.source == "adapter"
        raise BeforePayment()

    async def reopen(at: datetime) -> Engine:
        return await resume_run(
            catalog,
            root,
            clock=VirtualClock(start=at),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )

    async def scenario():
        engine = start_run(
            catalog,
            root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        stop_at = T0
        try:
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
            await engine.run_until_quiescent(T0)
            if restart_at != "empty" and not before_first_poll:
                watch.write_text("data")
                stop_at += timedelta(seconds=60)
                await engine.run_until_quiescent(stop_at)
            assert engine.oracle.store.job["w"].status == "RUNNING"
        finally:
            await _close(engine)
        prefix = _log_path(root).read_bytes()
        if before_first_poll:
            prefix = prefix.splitlines(keepends=True)[0]
            _log_path(root).write_bytes(prefix)
            assert read_watch_log(_log_path(root).parent).watch_seq == 1
            watch.write_text("data")
        elif restart_at == "replacement":
            replacement = tmp_path / "replacement"
            replacement.write_text("data")
            replacement.replace(watch)
        elif restart_at == "disappearance":
            watch.unlink()
        elif restart_at == "empty":
            watch.write_text("data")
        engine = await reopen(stop_at)
        if restart_at == "start-before-payment":
            try:
                with monkeypatch.context() as scoped:
                    scoped.setattr(Engine, "perform_owed_plans", cut_before_owed)
                    with pytest.raises(BeforePayment):
                        await engine.run_until_quiescent(stop_at)
            finally:
                await _close(engine)
            engine = await reopen(stop_at)
        try:
            if before_first_poll:
                await engine.run_until_quiescent(stop_at)
                assert engine.oracle.store.job["w"].status == "SUCCESS"
                assert engine.oracle.store.job["w"].exit_code == 0
                assert [r["kind"] for r in _lines(root)] == ["start", "sample"]
            else:
                await engine.run_until_quiescent(stop_at + timedelta(seconds=59))
                assert _log_path(root).read_bytes() == prefix
                await engine.run_until_quiescent(stop_at + timedelta(seconds=60))
                assert engine.oracle.store.job["w"].status == (
                    "SUCCESS" if restart_at == "sample" else "RUNNING"
                )
            if restart_at == "disappearance":
                watch.write_text("data")
                await engine.run_until_quiescent(stop_at + timedelta(seconds=120))
                assert engine.oracle.store.job["w"].status == "RUNNING"
            await engine.run_until_quiescent(stop_at + timedelta(seconds=180))
            assert engine.oracle.store.job["w"].status == "SUCCESS"
        finally:
            await _close(engine)
        assert _log_path(root).read_bytes().startswith(prefix)
        lines = _lines(root)
        assert sum(r["kind"] == "start" for r in lines) == 1
        dispatches = [r for r in _journal_records(root) if r["rec"] == "dispatch"]
        assert len(dispatches) == 1
        assert {r["run_id"] for r in lines} == {dispatches[0]["run_id"]}
        if before_first_poll:
            journal = read_records(root)
            [(seq, completion)] = [
                (seq, record)
                for seq, record in journal
                if record.kind == "input" and record.payload.get("kind") == "STATUS"
            ]
            assert completion.payload["source"] == (
                "reconcile" if restart_at == "start-before-payment" else "adapter"
            )
            [done] = [
                record.payload
                for _, record in journal
                if record.kind == "follow_up" and record.payload.get("event") == "done"
            ]
            assert done["seq"] == seq and done["attempt"] == dispatches[0]["run_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize("existence", ["stable", "immediate"])
def test_fw_legacy_glob_waiting_restart_uses_samples(tmp_path: Path, existence: str) -> None:
    root = tmp_path / "run"
    catalog = _catalog(tmp_path / "*.csv", min_size=0)

    async def scenario():
        engine = start_run(
            catalog,
            root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
        await engine.run_until_quiescent(T0)
        await _close(engine)
        start = _lines(root)[0]
        legacy = {
            "artifact_format_version": 1,
            "kind": "poll",
            "at": T0,
            "run_id": start["run_id"],
            "exists": False,
            "size": None,
            "qualifying": False,
            "stable_polls": 0,
        }
        prefix = canonical_bytes(start) + b"\n" + canonical_bytes(legacy) + b"\n"
        _log_path(root).write_bytes(prefix)
        (tmp_path / "a.csv").write_text("data")
        engine = await resume_run(
            catalog,
            root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        await engine.run_until_quiescent(T0 + timedelta(seconds=59))
        assert _log_path(root).read_bytes() == prefix
        await engine.run_until_quiescent(T0 + timedelta(seconds=60))
        assert engine.oracle.store.job["w"].status == "RUNNING"
        await engine.run_until_quiescent(T0 + timedelta(seconds=120))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await _close(engine)
        assert _log_path(root).read_bytes().startswith(prefix)
        assert [r["kind"] for r in _lines(root)] == ["start", "poll", "sample", "sample"]
        assert len([r for r in _journal_records(root) if r["rec"] == "dispatch"]) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [None, True, 2])
def test_watch_sample_version_refuses(tmp_path: Path, version) -> None:
    sample = _sample()
    if version is None:
        del sample["artifact_format_version"]
    else:
        sample["artifact_format_version"] = version
    with pytest.raises(EngineError, match="artifact_format_version"):
        _sample_log(tmp_path, [sample])
