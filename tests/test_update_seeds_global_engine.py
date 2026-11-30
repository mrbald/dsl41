"""An update sets a global its estate newly declares, through the engine (SEM-08, DL-579).

The application selects the globals and writes their names into its `config applied` record as
`seeded`, only when there are any; the record's `segment` carries them to every replay, and a
replay takes them from there alone. The engine's time advance after the application is the
input that sets each one and looks at its readers. The oracle's own scenarios are in
`test_update_seeds_global.py`.

The scenarios run on the virtual clock with fake command tasks. Every store a test leaves is
compared with its offline replay (`transitions_check`).
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from store_surgery import rows
from test_engine_stops_cookie import PGID, RUN_ID, _Procs
from test_update_condition_attempt_engine import _DiesAfterApplied
from test_update_one_transaction import Crash, Cut, Writes, _down, _feed, _plan, _restart
from test_update_settlement import SIGNALED, _adopt, _engine
from transitions_check import (  # noqa: F401 -- autouse
    rows_equal_their_replay,
    rows_equal_their_replay_once,
)

from dsl41 import reload_update
from dsl41.canon import canonical_bytes
from dsl41.reload_update import Admitted, Refused
from dsl41.runner import Engine
from dsl41.runner_control import ControlServer
from dsl41.runner_control import _applied as _answered
from dsl41.oracle_state import Event
from dsl41.runner_journal import (
    STORE_NAME,
    oracle_rows,
    read_backfill,
    read_snapshot,
    replay_store,
)
from dsl41.runner_store import SqliteStore
from dsl41.runner_update import UpdateRequest

#: the cause of the reader's attempt; the update applied configuration rev 2
CAUSE = "configuration rev 2 set H (DL-579)"


def _cmd(name: str, extra: str = "", command: str = "sleep 30") -> str:
    return f"insert_job: {name}\njob_type: c\ncommand: {command}\n{extra}\n"


#: the live estate: `Y` and `Z`, no global
OLD = _cmd("Y") + _cmd("Z")
#: the update declares `H` and adds `J`, which waits for `v(H) = go`
NEW = OLD + "insert_global: H\nvalue: go\n\n" + _cmd("J", "condition: v(H) = go\n")


def _applied(run_root: Path) -> tuple[int, dict[str, Any]]:
    [found] = [
        (seq, body)
        for seq, kind, body in rows(run_root)
        if kind == "config" and body.get("event") == "applied" and "token" in body
    ]
    return found


async def _update(engine: Engine, tmp_path: Path, text: str, rid: str = "u") -> Any:
    token = _plan(engine, tmp_path, text)
    answer = engine.request_update(UpdateRequest(token, 1, engine.baseline_id, rid))
    await engine.run_until_quiescent(engine.clock.now())
    return answer.result()


async def _set_global(engine: Engine, name: str, value: str) -> None:
    payload = {"name": name, "value": value}
    engine.inject(Event(at=engine.clock.now(), kind="SET_GLOBAL", payload=payload))
    await engine.run_until_quiescent(engine.clock.now())


def _advance_decision(run_root: Path, seq: int) -> dict[str, Any]:
    """The decision of the first input after the record at `seq`: the update's time advance."""
    return next(b for s, k, b in rows(run_root) if s > seq and k == "decision")


def _row(engine: Engine, job: str) -> tuple[str, int]:
    row = engine.oracle.store.job[job]
    return row.status, row.run_number


def _query_global(engine: Engine, tmp_path: Path, name: str) -> dict[str, Any]:
    """The `global` query's answer for `name`, from the control server's handler."""
    answer = ControlServer(engine, tmp_path / "unused.sock")._globals([name])
    assert answer["ok"] is True
    return dict(answer["globals"][name])


def _state(engine: Engine) -> dict[str, Any]:
    """The rows the comparison reads: every job's but the times, and every global's."""
    store = engine.oracle.store
    return {
        "jobs": {
            name: (row.status, row.run_number, row.started_by)
            for name, row in sorted(store.job.items())
        },
        "globals": {name: (row.value, row.state_rev) for name, row in store.globals_.items()},
    }


def test_sem08_dl579_the_engine_sets_a_newly_declared_global_and_starts_its_reader(
    tmp_path: Path,
) -> None:
    """The update with nothing to stop records `seeded: ["H"]`; its time advance sets `H` at
    revision 1, its decision names the revision, and `J` starts under the applied rev. `query
    global` answers `H`. The segment on the wire carries the names; the offline replay and a
    restart give the live engine's rows."""

    async def scenario() -> bytes:
        engine = _engine(tmp_path, OLD)
        try:
            await _feed(engine, "FORCE_STARTJOB", "Y")
            answer = await _update(engine, tmp_path, NEW)
            assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ()
            assert answer.applied.result()["seeded"] == ["H"]
            assert _query_global(engine, tmp_path, "H") == {
                "present": True,
                "value": "go",
                "state_rev": 1,
            }
            assert _row(engine, "J") == ("RUNNING", 1)
            assert engine.oracle.store.job["J"].started_by == CAUSE
            return canonical_bytes(oracle_rows(engine.oracle))
        finally:
            await _down(engine)

    live = asyncio.run(scenario())
    run_root = tmp_path / "run"
    seq, body = _applied(run_root)
    assert (body["added"], body["seeded"]) == (["J"], ["H"])
    assert "seeded" not in _answered(body)  # the update's answer on the wire does not show it
    later = [(k, b) for s, k, b in rows(run_root) if s > seq]
    assert [k for k, _ in later[:3]] == ["input", "decision", "dispatch"]
    assert later[1][1]["revisions"]["global:H"] == 1
    assert [(b["job"], b["run_number"], b["rev"]) for k, b in later if k == "dispatch"] == [
        ("J", 1, 2)
    ]
    with closing(SqliteStore(run_root / STORE_NAME, read_only=True)) as store:
        backfill = read_backfill(store, since=0, upto=store.last_seq()).records
        replayed = replay_store(store, where="observer")
    segments = [r for r in backfill if r["rec"] == "segment"]
    assert [(r["rev"], r.get("seeded")) for r in segments] == [(1, None), (2, ["H"])]
    assert canonical_bytes(oracle_rows(replayed.oracle)) == live

    async def restarted() -> bytes:
        engine = await _restart(tmp_path)
        try:
            return canonical_bytes(oracle_rows(engine.oracle))
        finally:
            await _down(engine)

    assert asyncio.run(restarted()) == live


def test_dl579_a_config_applied_record_without_the_field_replays_with_no_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log a build before DL-579 wrote: the same update, whose application selected no global,
    so its `config applied` record has no `seeded` key. Its replay sets nothing, though the
    candidate declares `H` and the live estate did not: nothing infers the names from them."""
    with monkeypatch.context() as patch:
        patch.setattr(reload_update, "seeded_globals", lambda *_: ())

        async def scenario() -> None:
            engine = _engine(tmp_path, OLD)
            try:
                await _update(engine, tmp_path, NEW)
                assert "H" not in engine.oracle.store.globals_
            finally:
                await _down(engine)

        asyncio.run(scenario())
    _seq, body = _applied(tmp_path / "run")
    assert "seeded" not in body and body["added"] == ["J"]
    with closing(SqliteStore(tmp_path / "run" / STORE_NAME, read_only=True)) as store:
        oracle = replay_store(store, where="observer").oracle
    assert "H" not in oracle.store.globals_ and oracle.store.job["J"].status == "INACTIVE"


def test_dl579_a_refused_update_that_declares_a_global_changes_nothing(tmp_path: Path) -> None:
    """Two plans read at rev 1: the first applies, so the second, which declares `H`, is
    refused `stale_plan`. The refusal writes nothing, sets no global and adds no job."""

    async def scenario() -> None:
        engine = _engine(tmp_path, OLD)
        try:
            first = _plan(engine, tmp_path, _cmd("Y") + _cmd("Z", command="sleep 31"))
            second = _plan(engine, tmp_path, NEW)
            engine.request_update(UpdateRequest(first, 1, engine.baseline_id, "a"))
            await engine.run_until_quiescent(engine.clock.now())
            assert engine.config_rev == 2
            before = (rows(tmp_path / "run"), _state(engine))
            answer = engine.request_update(UpdateRequest(second, 1, engine.baseline_id, "b"))
            await engine.run_until_quiescent(engine.clock.now())
            refusal = answer.result().decision
            assert isinstance(refusal, Refused) and refusal.code == "stale_plan"
            assert (rows(tmp_path / "run"), _state(engine)) == before
            assert "H" not in engine.oracle.store.globals_ and engine.oracle._seeded == {}
            assert "J" not in engine.oracle.catalog.jobs and engine.config_rev == 2
        finally:
            await _down(engine)

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["update.07", "update.08"])
def test_dl579_a_death_after_the_application_sets_the_global_at_the_first_input_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The engine dies after `config applied` commits and before its time advance does, on
    either apply row. The restart reads the seed from the segment and feeds no input of its
    own: `H` is absent. The first input of any kind, here `Y`'s FORCE_STARTJOB, sets it in its
    time half and starts `J` with the DL-579 cause. The rows equal an uncut run's that took the
    same input, but for the times."""
    stops = path == "update.08"
    new = NEW.replace("sleep 30\n\ninsert_global", "sleep 31\n\ninsert_global") if stops else NEW

    async def scenario(directory: Path, cut: bool) -> dict[str, Any] | None:
        directory.mkdir()
        engine = _engine(directory, OLD)
        try:
            await _feed(engine, "FORCE_STARTJOB", "Z")  # on update.08 the update stops `Z`
            with monkeypatch.context() as patch:
                if cut:
                    _DiesAfterApplied(patch)
                    with pytest.raises(Crash):
                        await _update(engine, directory, new)
                    return None
                answer = await _update(engine, directory, new)
                assert isinstance(answer.decision, Admitted)
                assert answer.decision.stop_set == (("Z",) if stops else ())
            assert engine.oracle.store.global_value("H") == "go"
            await _feed(engine, "FORCE_STARTJOB", "Y")
            return _state(engine)
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    uncut = asyncio.run(scenario(tmp_path / "uncut", cut=False))
    assert uncut is not None and uncut["globals"] == {"H": ("go", 1)}
    directory = tmp_path / "cut"
    assert asyncio.run(scenario(directory, cut=True)) is None
    seq, body = _applied(directory / "run")
    assert body["seeded"] == ["H"]
    assert not [k for s, k, _ in rows(directory / "run") if s > seq]  # died before the advance

    async def restarted() -> dict[str, Any]:
        engine = await _restart(directory)
        try:
            await engine.run_until_quiescent(engine.clock.now())
            assert not [k for s, k, _ in rows(directory / "run") if s > seq and k == "input"]
            assert "H" not in engine.oracle.store.globals_
            assert engine.oracle._seeded == {"H": ("go", 2)}
            await _feed(engine, "FORCE_STARTJOB", "Y")
            assert engine.oracle._seeded == {}
            assert engine.oracle.store.job["J"].started_by == CAUSE
            return _state(engine)
        finally:
            await _down(engine)

    assert asyncio.run(restarted()) == uncut


#: `J` waits for `v(H) = go`, with `H` declared at `a` in the live estate
DECLARED = OLD + "insert_global: H\nvalue: a\n\n" + _cmd("J", "condition: v(H) = go\n")


@pytest.mark.parametrize(
    ("old", "before", "new", "after", "seeded", "j"),
    [
        # rule 3: a SET_GLOBAL gave the name a row first; it keeps it
        (OLD, [("H", "mine")], NEW, ("mine", 1), None, "INACTIVE"),
        # rule 3: a tombstone is no row; the seed continues from its revision
        (OLD, [("H", "a"), ("H", "DELETE")], NEW, ("go", 2), ["H"], "RUNNING"),
        # rule 4: both estates declare it; a changed value sets nothing
        (DECLARED, [], DECLARED.replace("value: a", "value: go"), ("a", 1), None, "INACTIVE"),
        # rule 4: nor does it bring a deleted one back
        (
            DECLARED,
            [("H", "DELETE")],
            DECLARED.replace("value: a", "value: go"),
            None,
            None,
            "INACTIVE",
        ),
        # rule 5: a removed declaration changes no row
        (OLD + "insert_global: H\nvalue: a\n\n", [("H", "b")], OLD, ("b", 2), None, None),
    ],
    ids=["row", "tombstone", "value-changed", "deleted", "removed"],
)
def test_dl579_rules_3_to_5_through_a_staged_update(
    tmp_path: Path,
    old: str,
    before: list[tuple[str, str]],
    new: str,
    after: tuple[str, int] | None,
    seeded: list[str] | None,
    j: str | None,
) -> None:
    """Each case runs the operator's SET_GLOBALs, then a staged update with nothing to stop.
    The record keeps `seeded` only when the application set the global, and the time advance's
    decision names `global:H` only then."""

    async def scenario() -> None:
        engine = _engine(tmp_path, old)
        try:
            for name, value in before:
                await _set_global(engine, name, value)
            answer = await _update(engine, tmp_path, new)
            assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ()
            row = engine.oracle.store.globals_.get("H")
            assert (None if row is None else (row.value, row.state_rev)) == after
            job = engine.oracle.store.job.get("J")
            assert (None if job is None else job.status) == j
        finally:
            await _down(engine)

    asyncio.run(scenario())
    seq, body = _applied(tmp_path / "run")
    assert body.get("seeded") == seeded
    revisions = _advance_decision(tmp_path / "run", seq)["revisions"]
    assert revisions.get("global:H") == (after[1] if seeded else None)


def test_dl579_a_set_global_sent_while_the_update_stops_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selection is made at the application, after the stops. The update stops `Z` and
    declares `H`; while it stops, the operator sets `H=mine`. The application finds the row and
    seeds nothing: `H` keeps `mine` at revision 1 and `J`, which waits for `go`, does not start."""
    _Procs(monkeypatch, p4194311=(PGID, True, False))
    new = NEW.replace("sleep 30\n\ninsert_global", "sleep 31\n\ninsert_global")

    async def scenario() -> None:
        engine = _engine(tmp_path, OLD)
        try:
            await _feed(engine, "FORCE_STARTJOB", "Z")
            _adopt(engine, "Z", RUN_ID, PGID)
            answer = await _update(engine, tmp_path, new)
            assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ("Z",)
            assert engine.update.stopping
            await _set_global(engine, "H", "mine")
            assert engine.update.stopping
            engine.attempts.status_recorded(RUN_ID, SIGNALED)
            await engine.run_until_quiescent(engine.clock.now())
            assert not engine.update.stopping
            row = engine.oracle.store.globals_["H"]
            assert (row.value, row.state_rev) == ("mine", 1)
            assert _row(engine, "J") == ("INACTIVE", 0)
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    asyncio.run(scenario())
    seq, body = _applied(tmp_path / "run")
    assert "seeded" not in body and body["added"] == ["J"]
    assert "global:H" not in _advance_decision(tmp_path / "run", seq)["revisions"]


def test_dl579_a_snapshot_taken_while_the_seed_is_owed_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine dies between `config applied` and its time advance. The restart takes a
    snapshot while the seed is owed and stops; the next restart restores from that snapshot,
    and its first input sets `H` and starts `J`. That decision and the rows equal a replay of
    the store from genesis."""

    async def cut() -> None:
        engine = _engine(tmp_path, OLD)
        try:
            with monkeypatch.context() as patch:
                _DiesAfterApplied(patch)
                with pytest.raises(Crash):
                    await _update(engine, tmp_path, NEW)
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    asyncio.run(cut())

    async def snapshot() -> int:
        engine = await _restart(tmp_path)
        try:
            await engine.run_until_quiescent(engine.clock.now())
            assert engine.oracle._seeded == {"H": ("go", 2)}
            return engine.take_snapshot()
        finally:
            await _down(engine)

    taken = asyncio.run(snapshot())
    applied, _body = _applied(tmp_path / "run")
    with closing(SqliteStore(tmp_path / "run" / STORE_NAME, read_only=True)) as store:
        stored = read_snapshot(store, where="test")
    assert stored is not None and stored.seq >= taken > applied
    assert stored.rows.seeded == {"H": ("go", 2)}

    async def restored() -> bytes:
        engine = await _restart(tmp_path)
        try:
            assert engine.oracle._seeded == {"H": ("go", 2)}
            await _feed(engine, "FORCE_STARTJOB", "Y")
            assert engine.oracle._seeded == {}
            assert _row(engine, "J") == ("RUNNING", 1)
            return canonical_bytes(oracle_rows(engine.oracle))
        finally:
            await _down(engine)

    live = asyncio.run(restored())
    decision = _advance_decision(tmp_path / "run", applied)
    assert decision["revisions"]["global:H"] == 1
    with closing(SqliteStore(tmp_path / "run" / STORE_NAME, read_only=True)) as store:
        replayed = replay_store(store, where="observer")
    assert replayed.anchor is None  # from genesis
    assert canonical_bytes(oracle_rows(replayed.oracle)) == live


def test_dl579_a_cut_before_the_application_commits_seeds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine dies at the update's one transaction, before it commits. The restart finds the
    old revision: no `H`, no `J`, no owed seed, and its first input sets nothing."""

    async def cut() -> None:
        with monkeypatch.context() as patch:
            writes = Writes(patch, Cut(1, before=True))
            engine = _engine(tmp_path, OLD)
            try:
                token = _plan(engine, tmp_path, NEW)
                writes.armed = True
                engine.request_update(UpdateRequest(token, 1, engine.baseline_id, "u"))
                with pytest.raises(Crash, match="before write 1"):
                    await engine.run_until_quiescent(engine.clock.now())
            finally:
                writes.armed = False
                await _down(engine)

    asyncio.run(cut())
    assert not [b for _, k, b in rows(tmp_path / "run") if k == "config" and "token" in b]

    async def restarted() -> None:
        engine = await _restart(tmp_path)
        try:
            assert engine.config_rev == 1 and engine.oracle._seeded == {}
            await _feed(engine, "FORCE_STARTJOB", "Y")
            assert "H" not in engine.oracle.store.globals_
            assert "J" not in engine.oracle.catalog.jobs
        finally:
            await _down(engine)

    asyncio.run(restarted())
