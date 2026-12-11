"""A file watch of a job an update names launches and polls nothing while the update waits, also
after a restart, and is taken up after the application only while its run is still live there
(DL-526, DL-432). A restart classifies a watch's durable evidence first: a complete log is fed,
a run that ended is closed, a log that does not read as the attempt's is quarantined, and only an
unfinished watch of a live run is held for the update. After the application a watch the update
changed is replaced: its attempt is closed with plan `rerun` and a new attempt of its run watches
from an empty log (DL-566). An application that finishes while the engine drains launches no
watch: the restart dispatches the replacement (DL-565).

The scenarios run on the virtual clock with `test_engine_stops_cookie`'s process stand-ins. The
update waits for `j`, a changed command whose stand-in wrapper records its end when the test
says, which ends the stop (DL-576); `w` is a file watch on a file that appears only where a test
writes it. Each `Engine._launch` is counted, and each line of `watch.jsonl` is one poll.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from reload_fixtures import prepare_estate, write_config
from store_surgery import rows
from store_surgery import update as rewrite
from test_engine_stops_cookie import PGID, T0, _Procs
from test_update_atomic import _update_steps
from test_update_owned_processes import _crash, _observed, _stopping
from test_update_settlement import SIGNALED, _close, _jil, _plan, _request

from dsl41 import main_config as main
from dsl41.canon import canonical_bytes, decode
from dsl41.oracle_state import Event
from dsl41.reload_update import Admitted
from dsl41.runner import Engine
from dsl41.runner_adapters import (
    ARTIFACT_FORMAT_VERSION,
    WATCH_LOG,
    FakeAdapter,
    FileWatcherAdapter,
    append_watch_line,
)
from dsl41.runner_clock import VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_journal import StoredStateRefused, decode_snapshot, open_reader
from dsl41.runner_startup import resume_run, start_run
from dsl41.runner_update import EngineUpdate, UpdateRequest

#: the watch interval before and after the update
OLD_S, NEW_S = 60, 90


def _watch(tmp_path: Path, name: str = "w", interval: int = OLD_S, extra: str = "") -> str:
    return (
        f"insert_job: {name}\njob_type: f\nwatch_file: {tmp_path / 'never'}\n"
        f"watch_interval: {interval}\n{extra}\n"
    )


def _estate(tmp_path: Path, text: str, existence: str) -> Path:
    directory = tmp_path / "estate"
    semantics = f'semantics = {{fw-existence = "{existence}"}}\n'
    write_config(directory, estate=semantics if existence != "stable" else "")
    (directory / "jobs.jil").write_text(text)
    (directory / "non-idempotent.toml").write_text("")
    return directory


def _adapters(existence: str) -> dict[str, Any]:
    return {"CMD": FakeAdapter(default=None), "FW": FileWatcherAdapter(existence=existence)}  # type: ignore[arg-type]


def _start(tmp_path: Path, text: str, existence: str) -> Engine:
    estate = prepare_estate(_estate(tmp_path, text, existence))
    return start_run(
        estate.catalog,
        tmp_path / "run",
        source_capture=main.encoded_parts(estate),
        launched=main.profile_of(estate),
        clock=VirtualClock(start=T0),
        adapters=_adapters(existence),
        settings=EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
    )


async def _resume(tmp_path: Path, at: datetime, existence: str) -> Engine:
    return await resume_run(
        prepare_estate(tmp_path / "estate").catalog,
        tmp_path / "run",
        clock=VirtualClock(start=at),
        adapters=_adapters(existence),
        settings=EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
    )


def _launches(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, str | None, Any]]:
    """Every `Engine._launch` from now on: job, run, run id and the watch interval it runs."""
    launches: list[tuple[str, int, str | None, Any]] = []
    real = Engine._launch

    def counted(self: Engine, job_ir: Any, run_number: int, adapter: Any, **kwargs: Any) -> None:
        interval = getattr(job_ir.exec_, "watch_interval", None)
        launches.append((job_ir.name, run_number, kwargs.get("run_id"), interval))
        real(self, job_ir, run_number, adapter, **kwargs)

    monkeypatch.setattr(Engine, "_launch", counted)
    return launches


def _polls(tmp_path: Path, run: int = 1) -> int:
    """The lines of `w`'s watch log: the start line and one per poll."""
    log = tmp_path / "run" / "runs" / f"w.{run}" / WATCH_LOG
    return len(log.read_bytes().splitlines()) if log.exists() else 0


def _at_application(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """What holds when `config applied` is journaled: the polls of `w` so far."""
    seen: dict[str, Any] = {}
    journal_applied = EngineUpdate.journal_applied

    def probed(self: EngineUpdate, application: Any) -> Any:
        seen["polls"] = _polls(tmp_path)
        return journal_applied(self, application)

    monkeypatch.setattr(EngineUpdate, "journal_applied", probed)
    return seen


def _journal(tmp_path: Path) -> list[tuple[str, dict[str, Any]]]:
    return [(kind, body) for _, kind, body in rows(tmp_path / "run")]


def _applied(journal: list[tuple[str, dict[str, Any]]]) -> tuple[int, dict[str, Any]]:
    """The index and body of the update's `config applied` (the start's has no token)."""
    [found] = [
        (i, b)
        for i, (k, b) in enumerate(journal)
        if (k, b.get("event")) == ("config", "applied") and "token" in b
    ]
    return found


def _of(journal: list[tuple[str, dict[str, Any]]], attempt: str) -> list[tuple[int, str, str]]:
    """The outcome and plan records of `attempt`: index, kind and outcome or plan."""
    return [
        (i, k, str(b.get("outcome") if k == "outcome" else b.get("plan")))
        for i, (k, b) in enumerate(journal)
        if b.get("attempt") == attempt
        and (k == "outcome" or (k == "follow_up" and b.get("event") == "plan"))
    ]


def _dispatches(journal: list[tuple[str, dict[str, Any]]], job: str) -> list[tuple[int, int, int]]:
    """Each `dispatch` of `job`: index, run number and rev."""
    return [
        (i, b["run_number"], b["rev"])
        for i, (k, b) in enumerate(journal)
        if k == "dispatch" and b["job"] == job
    ]


def _replaced(journal: list[tuple[str, dict[str, Any]]], attempt: str) -> str:
    """DL-566: `attempt` was closed after `config applied`, stopped with plan `rerun`, and one
    new attempt of run 1 was dispatched under rev 2. Answers its id."""
    applied, _body = _applied(journal)
    ended = _of(journal, attempt)
    assert [(kind, what) for _i, kind, what in ended] == [
        ("outcome", "stopped"),
        ("follow_up", "rerun"),
    ]
    assert all(i > applied for i, _kind, _what in ended)
    found = [b for k, b in journal if k == "dispatch" and b["job"] == "w"]
    assert [(b["run_number"], b["ordinal"], b["rev"]) for b in found] == [(1, 1, 1), (1, 2, 2)]
    return str(found[1]["attempt"])


def _line(at: datetime, run_id: str, *, size: int | None, stable: int) -> dict[str, Any]:
    return {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "at": at,
        "exists": size is not None,
        "kind": "poll",
        "qualifying": size is not None,
        "run_id": run_id,
        "size": size,
        "stable_polls": stable,
    }


def _rewrite(tmp_path: Path, run_id: str | None, polls: list[dict[str, Any]]) -> None:
    """`w`'s watch log replaced by a start line naming `run_id` and `polls`."""
    log = tmp_path / "run" / "runs" / "w.1" / WATCH_LOG
    log.unlink()
    start = {"artifact_format_version": ARTIFACT_FORMAT_VERSION, "at": T0, "kind": "start"}
    append_watch_line(log, {**start, "run_id": run_id})
    for line in polls:
        append_watch_line(log, line)


async def _admitted_then_killed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    existence: str = "stable",
    unnamed: bool = False,
    during: tuple[Event, ...] = (),
) -> dict[str, str]:
    """`j` and `w` run (and `v`, a watch the update does not name, with `unnamed`); an update
    that changes `j` and `w` is admitted, `during` is fed while it waits for `j`'s stop, and
    the engine dies. Answers each job's attempt id."""
    extra = _watch(tmp_path, "v") if unnamed else ""
    engine = _start(tmp_path, _jil({"j": "sleep 30"}) + _watch(tmp_path) + extra, existence)
    jobs = ("j", "w", "v") if unnamed else ("j", "w")
    for job in jobs:
        engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": job}))
    await engine.run_until_quiescent(T0)
    attempt, _wrapper = _observed(engine, "j", PGID)
    assert engine.journal is not None
    attempts = {o.job: a for a, o in engine.journal.open.attempts.items()}
    assert attempts["j"] == attempt
    changed = _jil({"j": "sleep 31"}) + _watch(tmp_path, interval=NEW_S) + extra
    _estate(tmp_path, changed, existence)
    answer = await _request(engine, _plan(engine, tmp_path))
    assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ("j", "w")
    for event in during:
        engine.inject(event)
    await engine.run_until_quiescent(T0)
    await _stopping(engine, attempt)
    assert engine.update.stopping and engine.config_rev == 1
    await _crash(engine)
    return attempts


async def _restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attempts: dict[str, str],
    at: datetime,
    *,
    apply: bool,
    existence: str = "stable",
) -> list[object]:
    """Restart at `at`; the catch-up observes `j`, which ended with the engine, so the loop's
    first look at the update applies it (DL-576). With `apply` the loop then runs on, else the
    engine is killed again. Answers what held after the first look and, with `apply`, after the
    application."""
    _steps, first = _update_steps(monkeypatch)
    seen: list[object] = []
    engine = await _resume(tmp_path, at, existence)
    loop = asyncio.ensure_future(engine.run_until_quiescent(at))
    try:
        async with asyncio.timeout(30):  # a guard against a hang only
            await first.wait()
            seen.append((engine.update.stopping, engine.config_rev, sorted(engine.live_jobs())))
            if not apply:
                loop.cancel()
                await _crash(engine)
                return seen
            await loop
        await engine.run_until_quiescent(at)
        seen.append((engine.update.stopping, engine.config_rev, sorted(engine.live_jobs())))
    finally:
        if apply:
            engine.stops.cancel_all()
            await engine.shutdown()
            _close(engine)
    return seen


# ---------------------------------------------------------------- a restart while the update waits


def test_a_held_watch_is_not_launched_across_a_restart_and_is_taken_up_once_after_the_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-526, DL-432, DL-566: the engine dies while an update that changes `j` and `w` waits
    for `j`'s stop. The restart neither launches `w` nor lets it poll before the application,
    which its first look makes: `j` ended with the engine. After it, `w` is replaced once: its
    attempt is closed with plan `rerun`, and one new attempt of its run is launched under the
    applied definition; `config applied` names it `rerun`."""
    _Procs(monkeypatch)
    attempts = asyncio.run(_admitted_then_killed(tmp_path, monkeypatch))
    polls = _polls(tmp_path)
    launches = _launches(monkeypatch)
    probe = _at_application(monkeypatch, tmp_path)
    seen = asyncio.run(
        _restart(tmp_path, monkeypatch, attempts, T0 + timedelta(minutes=2), apply=True)
    )
    assert seen[-1] == (False, 2, ["j", "w"])
    assert probe["polls"] == polls
    journal = _journal(tmp_path)
    _at, applied = _applied(journal)
    assert ["w", "rerun"] in applied["stopped"]
    new = _replaced(journal, attempts["w"])
    assert [launch for launch in launches if launch[0] == "w"] == [("w", 1, new, NEW_S)]


def test_a_watch_only_the_stop_list_names_is_held_after_a_restart_and_taken_up_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-526, DL-527: the engine dies while an update that changes `j` and `w` waits for `j`'s
    stop. The test narrows the recorded intent's `filter` by hand to `j` (DL-491). The stop
    list still names `w`'s attempt, so the restart holds the watch through it alone: it neither
    launches nor polls before the application. After it, `w` is replaced once, under the
    applied definition (DL-566)."""
    _Procs(monkeypatch)
    attempts = asyncio.run(_admitted_then_killed(tmp_path, monkeypatch))
    polls = _polls(tmp_path)
    [(seq, intent)] = [
        (seq, body)
        for seq, kind, body in rows(tmp_path / "run")
        if (kind, body.get("event")) == ("config", "intent")
    ]
    assert "w" in intent["filter"] and "w" in [entry["job"] for entry in intent["stop"]]
    rewrite(tmp_path / "run", seq, {**intent, "filter": ["j"]})
    launches = _launches(monkeypatch)
    probe = _at_application(monkeypatch, tmp_path)
    seen = asyncio.run(
        _restart(tmp_path, monkeypatch, attempts, T0 + timedelta(minutes=2), apply=True)
    )
    assert seen[-1] == (False, 2, ["j", "w"])
    assert probe["polls"] == polls
    journal = _journal(tmp_path)
    _at, applied = _applied(journal)
    assert ["w", "rerun"] in applied["stopped"]
    new = _replaced(journal, attempts["w"])
    assert [launch for launch in launches if launch[0] == "w"] == [("w", 1, new, NEW_S)]


class _Died(Exception):
    """The engine dies inside the loop."""


def test_a_watch_only_the_filter_holds_is_held_after_a_restart_and_taken_up_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-526, DL-235: on the real clock, a KILLJOB of `w`, an update that changes `j` and `w`,
    and an operator's RUNNING for `w`'s run are taken in one turn of the loop. The KILLJOB
    takes `w`'s task from the live set and cancels it, and nothing is reaped before the next
    input: the admission finds `w`'s row TERMINATED and no process of `w`, so its stop list
    names `j` alone while its dispatch filter holds `w`. The RUNNING makes the same run live
    again, and the engine dies before the cancelled task is reaped, so `w`'s attempt is still
    open. The restart holds `w` while the update waits. After the application `w`, which the
    update changed, is replaced once under the applied definition (DL-566), and `config
    applied` names no entry for it."""
    from test_update_wiring import TIMEOUT_S

    from dsl41.runner_clock import RealClock

    _Procs(monkeypatch)
    seen: dict[str, Any] = {}
    real = Engine._admit_and_apply

    async def dying(self: Engine, pending: Any) -> Any:
        out = await real(self, pending)
        ev = pending.ev
        if ev is not None and ev.kind == "STATUS" and ev.payload.get("job") == "w":
            seen["unreaped"] = ("w" not in self._live, len(self._killed), len(self._reaping))
            raise _Died
        return out

    def engine_of(clock: Any) -> dict[str, Any]:
        return {
            "clock": clock,
            "adapters": _adapters("stable"),
            "settings": EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
            "hold_open": True,
        }

    async def first() -> None:
        text = _jil({"j": "sleep 30"}) + _watch(tmp_path)
        estate = prepare_estate(_estate(tmp_path, text, "stable"))
        engine = start_run(
            estate.catalog,
            tmp_path / "run",
            source_capture=main.encoded_parts(estate),
            launched=main.profile_of(estate),
            **engine_of(RealClock()),
        )
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        try:
            async with asyncio.timeout(TIMEOUT_S):  # a guard against a hang only
                for job in ("j", "w"):
                    engine.inject(
                        Event(at=engine.now_present(), kind="FORCE_STARTJOB", payload={"job": job})
                    )
                while not ({"j", "w"} <= engine.live_jobs() and _polls(tmp_path) >= 2):
                    await asyncio.sleep(0.01)
            attempt, _wrapper = _observed(engine, "j", PGID)
            assert engine.journal is not None
            [seen["w"]] = [a for a, o in engine.journal.open.attempts.items() if o.job == "w"]
            seen["j"] = attempt
            changed = _jil({"j": "sleep 31"}) + _watch(tmp_path, interval=NEW_S)
            _estate(tmp_path, changed, "stable")
            token = _plan(engine, tmp_path)
            seen["polls"] = _polls(tmp_path)
            monkeypatch.setattr(Engine, "_admit_and_apply", dying)
            # one turn of the loop takes the three, in this order
            engine.inject(Event(at=engine.now_present(), kind="KILLJOB", payload={"job": "w"}))
            engine.request_update(UpdateRequest(token, 1, engine.baseline_id, "u1"))
            running = {"job": "w", "status": "RUNNING"}
            engine.inject(Event(at=engine.now_present(), kind="STATUS", payload=running))
            with pytest.raises(_Died):
                async with asyncio.timeout(TIMEOUT_S):  # a guard against a hang only
                    await loop
        finally:
            monkeypatch.setattr(Engine, "_admit_and_apply", real)
            await engine.shutdown()
            _close(engine)

    asyncio.run(first())
    assert seen["unreaped"] == (True, 1, 1)
    journal = _journal(tmp_path)
    [intent] = [b for k, b in journal if (k, b.get("event")) == ("config", "intent")]
    assert [entry["job"] for entry in intent["stop"]] == ["j"] and "w" in intent["filter"]
    assert _of(journal, seen["w"]) == []
    launches = _launches(monkeypatch)
    probe = _at_application(monkeypatch, tmp_path)

    async def restart() -> None:
        _steps, looked = _update_steps(monkeypatch)
        engine = await resume_run(
            prepare_estate(tmp_path / "estate").catalog,
            tmp_path / "run",
            **engine_of(RealClock()),
        )
        assert engine.update._answer is not None
        applied = engine.update._answer.applied
        assert applied is not None
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        try:
            async with asyncio.timeout(TIMEOUT_S):  # a guard against a hang only
                await looked.wait()
                await applied
            live = engine._live.get("w")
            seen["live"] = None if live is None else (live.run_number, live.attempt)
        finally:
            engine.stops.cancel_all()
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await engine.shutdown()
            _close(engine)

    asyncio.run(restart())
    assert probe["polls"] == seen["polls"]
    journal = _journal(tmp_path)
    _at, body = _applied(journal)
    assert [entry for entry in body["stopped"] if entry[0] == "w"] == []
    new = _replaced(journal, seen["w"])
    assert [launch for launch in launches if launch[0] == "w"] == [("w", 1, new, NEW_S)]
    assert seen["live"] == (1, new)


@pytest.mark.parametrize(
    "case", ["complete", "immediate-first-poll", "run-ended", "foreign-log", "unreadable-log"]
)
def test_a_restart_classifies_a_named_watchs_evidence_before_it_holds_the_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """DL-526, PR-34a, DL-258, DL-242, DL-118: a restart reads a named watch's evidence before
    the update can hold it. A complete log, or a qualifying first poll under `fw-existence=
    immediate`, is the watch's outcome: its outcome, its plan and its feed precede `config
    applied`. A run that ended is closed with no plan, and a log that does not read as the
    attempt's is quarantined; both before the application. None of them launches `w`.

    Every log here but `run-ended`'s is written by hand (DL-491). The admission cancels the
    watch in the step that journals the intent, so no poll follows it: the complete and the
    immediate logs arise only from a root an earlier build wrote. The foreign and the unreadable
    logs stand for disk corruption."""
    existence = "immediate" if case == "immediate-first-poll" else "stable"
    killjob = (Event(at=T0, kind="KILLJOB", payload={"job": "w"}),)
    during = killjob if case == "run-ended" else ()
    _Procs(monkeypatch)
    attempts = asyncio.run(
        _admitted_then_killed(tmp_path, monkeypatch, existence=existence, during=during)
    )
    watch = attempts["w"]
    later = T0 + timedelta(seconds=30)
    if case == "complete":
        _rewrite(
            tmp_path,
            watch,
            [_line(T0, watch, size=None, stable=0), _line(later, watch, size=6, stable=1)]
            + [_line(later + timedelta(seconds=1), watch, size=6, stable=2)],
        )
    elif case == "immediate-first-poll":
        _rewrite(tmp_path, watch, [_line(T0, watch, size=6, stable=1)])
    elif case == "foreign-log":
        _rewrite(tmp_path, "someone-else", [])
    elif case == "unreadable-log":
        log = tmp_path / "run" / "runs" / "w.1" / WATCH_LOG
        log.write_bytes(b'{"kind": "poll"}\n')
    launches = _launches(monkeypatch)
    at = T0 + timedelta(minutes=2)
    seen = asyncio.run(
        _restart(tmp_path, monkeypatch, attempts, at, apply=True, existence=existence)
    )
    assert seen[-1] == (False, 2, ["j"])  # the first look applies: j ended with the engine
    assert [launch for launch in launches if launch[0] == "w"] == []
    journal = _journal(tmp_path)
    applied, body = _applied(journal)
    assert ["w", "none"] in body["stopped"]
    ended = _of(journal, watch)
    expected = {
        "complete": ("natural", "complete"),
        "immediate-first-poll": ("natural", "complete"),
        "run-ended": ("stopped", "none"),
        "foreign-log": ("unobservable", "hold"),
        "unreadable-log": ("unobservable", "hold"),
    }[case]
    assert [(kind, what) for _i, kind, what in ended] == [
        ("outcome", expected[0]),
        ("follow_up", expected[1]),
    ]
    assert all(i < applied for i, _kind, _what in ended)
    if expected[1] == "complete":
        [feed] = [
            i
            for i, (k, b) in enumerate(journal)
            if k == "input" and b.get("kind") == "STATUS" and b["payload"]["job"] == "w"
        ]
        assert ended[-1][0] < feed < applied


def test_a_watch_of_a_job_the_update_does_not_name_is_resumed_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-526, DL-522: only named jobs wait. `v`, a running watch the update does not name, is
    taken up by the restart's catch-up under its own attempt id; the first look then applies
    the update, `j` having ended with the engine (DL-576)."""
    _Procs(monkeypatch)
    attempts = asyncio.run(_admitted_then_killed(tmp_path, monkeypatch, unnamed=True))
    launches = _launches(monkeypatch)
    at = T0 + timedelta(minutes=2)
    seen = asyncio.run(_restart(tmp_path, monkeypatch, attempts, at, apply=False))
    [(stopping, rev, live)] = seen
    assert not stopping and rev == 2 and "v" in live
    assert [launch[:3] for launch in launches if launch[0] == "v"] == [("v", 1, attempts["v"])]


# ---------------------------------------------------------------- the application takes a watch up


async def _live_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    launches: list[tuple[str, int, str | None, Any]],
) -> dict[str, Any]:
    """`j` and `w` run; an update that changes `j` and changes, removes or retypes `w` waits
    for `j`'s stop. With `deadline`, `w`'s `term_run_time` falls at the instant `j`'s stop ends;
    with `newer-run`, `w` is killed and started again while the update waits. Answers `w`'s
    attempt id, its row and the live jobs after the application, and the launches of `w` after
    the admission."""
    limit = "term_run_time: 1\n" if case == "deadline" else ""
    engine = _start(tmp_path, _jil({"j": "sleep 30"}) + _watch(tmp_path, extra=limit), "stable")
    seen: dict[str, Any] = {}
    try:
        for job in ("j", "w"):
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        attempt, wrapper = _observed(engine, "j", PGID)
        assert engine.journal is not None and wrapper is not None
        [seen["w"]] = [a for a, o in engine.journal.open.attempts.items() if o.job == "w"]
        new = {
            "deadline": _watch(tmp_path, interval=NEW_S, extra=limit),
            "current": _watch(tmp_path, interval=NEW_S),
            "newer-run": _watch(tmp_path, interval=NEW_S),
            "removed": "",
            "retyped": "insert_job: w\njob_type: c\ncommand: true\n\n",
        }[case]
        _estate(tmp_path, _jil({"j": "sleep 31"}) + new, "stable")
        answer = await _request(engine, _plan(engine, tmp_path))
        assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ("j", "w")
        await _stopping(engine, attempt)
        del launches[:]
        if case == "newer-run":
            for kind in ("KILLJOB", "FORCE_STARTJOB"):
                engine.inject(Event(at=T0, kind=kind, payload={"job": "w"}))
        await engine.run_until_quiescent(T0)
        assert engine.update.stopping
        if case == "deadline":
            due = engine.oracle.next_timer_due()
            assert due is not None and due > T0
            await engine.clock.wait_until(due)  # the stop ends at the deadline's instant
            seen["due"] = engine.oracle.store.job["w"].status
        engine.attempts.status_recorded(attempt, SIGNALED)
        wrapper.cancel()
        await engine.run_until_quiescent(engine.clock.now())
        assert not engine.update.stopping and engine.config_rev == 2
        row = engine.oracle.store.job.get("w")
        seen["row"] = None if row is None else (row.status, row.run_number)
        live = engine._live.get("w")
        seen["live"] = None if live is None else (live.run_number, live.attempt)
        seen["launches"] = [launch for launch in launches if launch[0] == "w"]
    finally:
        engine.stops.cancel_all()
        await engine.shutdown()
        _close(engine)
    return seen


def test_a_watch_whose_run_the_applications_time_advance_ends_is_closed_once_and_not_launched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-526, DL-432: `w`'s `term_run_time` deadline falls at the instant the update applies.
    The record chooses `rerun` while `w`'s run is live; the time advance after it ends the run.
    The watch is then closed once with no plan and not launched."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_live_update(tmp_path, monkeypatch, "deadline", launches))
    assert seen["due"] == "RUNNING"
    assert seen["row"] == ("TERMINATED", 1) and seen["live"] is None
    assert seen["launches"] == []
    journal = _journal(tmp_path)
    applied, body = _applied(journal)
    assert ["w", "rerun"] in body["stopped"]
    ended = _of(journal, seen["w"])
    assert [(kind, what) for _i, kind, what in ended] == [
        ("outcome", "stopped"),
        ("follow_up", "none"),
    ]
    assert all(i > applied for i, _kind, _what in ended)


@pytest.mark.parametrize("case", ["current", "removed", "retyped", "newer-run"])
def test_after_the_application_a_cancelled_watch_is_taken_up_only_while_its_run_is_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """DL-526, DL-432, DL-566: a changed watch whose run is still current is replaced once: its
    attempt is closed with plan `rerun`, and a new attempt of its run is launched under the
    applied definition. A removed or retyped watch is
    closed once with no plan and not launched. A watch killed and started again while the
    update waits is closed, and its newer run is dispatched once, after the application, under
    the applied revision, and keeps its own task."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_live_update(tmp_path, monkeypatch, case, launches))
    journal = _journal(tmp_path)
    applied, body = _applied(journal)
    watch = seen["w"]
    ended = [(kind, what) for _i, kind, what in _of(journal, watch)]
    if case == "current":
        assert ["w", "rerun"] in body["stopped"]
        new = _replaced(journal, watch)
        assert seen["launches"] == [("w", 1, new, NEW_S)]
        assert seen["live"] == (1, new)
        return
    assert ["w", "none"] in body["stopped"]
    assert ended == [("outcome", "stopped"), ("follow_up", "none")]
    assert all(i > applied for i, _kind, _what in _of(journal, watch))
    if case == "newer-run":
        [(at, run, rev)] = [d for d in _dispatches(journal, "w") if d[1] == 2]
        assert at > applied and (run, rev) == (2, 2)
        assert [launch[:2] for launch in seen["launches"]] == [("w", 2)]
        assert seen["live"] is not None and seen["live"][0] == 2
        assert seen["row"] == ("RUNNING", 2)
    else:
        assert seen["launches"] == [] and seen["live"] is None


# ---------------------------------------------------------------- the application during a drain

#: `k`'s process group: a command the update does not name, whose stop holds the drain open
OTHER_PGID = PGID + 1


async def _drained_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    launches: list[tuple[str, int, str | None, Any]],
) -> dict[str, Any]:
    """`j`, `k`, `w` and `v` run; an update that changes `j` and changes or removes `w` waits
    for `j`'s stop, and the engine begins to drain, which stops `k` too. `j`'s stop ends while
    `k`'s is still pending, so the update applies and finishes while the lifecycle is DRAINING;
    then `k`'s stop ends and the drain ends. With `deadline`, `w`'s `term_run_time` falls at the
    instant the update applies. `v` is a watch the update does not name, live when the drain
    begins. Answers the attempt ids, the lifecycle and `w`'s launches at each decision of
    `Engine.resume_cancelled`, what holds at each step, and the launches after the drain
    began."""
    limit = "term_run_time: 1\n" if case == "deadline" else ""
    unnamed = _watch(tmp_path, "v")
    engine = _start(
        tmp_path,
        _jil({"j": "sleep 30", "k": "sleep 30"}) + _watch(tmp_path, extra=limit) + unnamed,
        "stable",
    )
    seen: dict[str, Any] = {"decisions": []}
    resume_cancelled = Engine.resume_cancelled

    def decided(self: Engine, job: str, run: int, run_id: str | None, *, take_up: bool) -> None:
        state = self.lifecycle.state
        resume_cancelled(self, job, run, run_id, take_up=take_up)
        mine = [launch for launch in launches if launch[0] == job]
        seen["decisions"].append((job, take_up, state, mine))

    monkeypatch.setattr(Engine, "resume_cancelled", decided)
    try:
        for job in ("j", "k", "w", "v"):
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        attempt, wrapper = _observed(engine, "j", PGID)
        other, other_wrapper = _observed(engine, "k", OTHER_PGID)
        assert engine.journal is not None and wrapper is not None and other_wrapper is not None
        seen.update({o.job: a for a, o in engine.journal.open.attempts.items()})
        new = {
            "current": _watch(tmp_path, interval=NEW_S),
            "deadline": _watch(tmp_path, interval=NEW_S, extra=limit),
            "removed": "",
        }[case]
        _estate(tmp_path, _jil({"j": "sleep 31", "k": "sleep 30"}) + new + unnamed, "stable")
        answer = await _request(engine, _plan(engine, tmp_path))
        assert isinstance(answer.decision, Admitted) and answer.decision.stop_set == ("j", "w")
        await _stopping(engine, attempt)
        stop = engine.request_stop()
        await engine.run_until_quiescent(T0)
        await _stopping(engine, other)
        seen["draining"] = (stop.result(), engine.update.stopping, sorted(engine.live_jobs()))
        del launches[:]
        if case == "deadline":
            due = engine.oracle.next_timer_due()
            assert due is not None and due > T0
            await engine.clock.wait_until(due)  # the stop ends at the deadline's instant
            seen["due"] = engine.oracle.store.job["w"].status
        engine.attempts.status_recorded(attempt, SIGNALED)
        wrapper.cancel()
        await engine.run_until_quiescent(engine.clock.now())
        row = engine.oracle.store.job.get("w")
        seen["applied"] = (
            engine.lifecycle.state,
            engine.update.stopping,
            engine.config_rev,
            sorted(engine.live_jobs()),
            None if row is None else (row.status, row.run_number),
        )
        other_wrapper.cancel()  # the wrapper's task is collected first, then its record lands
        await engine.run_until_quiescent(engine.clock.now())
        engine.attempts.status_recorded(other, SIGNALED)
        await engine.run_until_quiescent(engine.clock.now())
        seen["stopped"] = (
            engine.lifecycle.state,
            engine.leaving_record,
            engine.config_rev,
            sorted(engine.live_jobs()),
        )
        opened = engine.journal.open.attempts
        seen["stops"] = {job: o.stop for job in ("v", "w") if (o := opened.get(seen[job]))}
        seen["launches"] = list(launches)
    finally:
        engine.stops.cancel_all()
        await engine.shutdown()
        _close(engine)
    return seen


def _shutdown_at(journal: list[tuple[str, dict[str, Any]]]) -> int:
    """The index of the drain's `clean_shutdown` record."""
    [found] = [
        i for i, (k, b) in enumerate(journal) if (k, b.get("event")) == ("engine", "clean_shutdown")
    ]
    return found


async def _restarted(tmp_path: Path, at: datetime) -> dict[str, Any]:
    """Restart at `at`; once the restart is up, the watched file appears, and the clock runs
    until both watches have completed. Answers the rows and live jobs at each point."""
    engine = await _resume(tmp_path, at, "stable")
    seen: dict[str, Any] = {}
    try:
        await engine.run_until_quiescent(at)
        store = engine.oracle.store.job
        seen["up"] = (sorted(engine.live_jobs()), {job: store[job].status for job in ("v", "w")})
        (tmp_path / "never").write_text("ready\n")
        later = at
        while {store[job].status for job in ("v", "w")} != {"SUCCESS"}:
            later += timedelta(seconds=NEW_S)
            assert later < at + timedelta(hours=1), "the watches never completed"
            await engine.run_until_quiescent(later)
        seen["done"] = {job: (store[job].status, store[job].run_number) for job in ("v", "w")}
    finally:
        await engine.shutdown()
        _close(engine)
    return seen


def test_a_watch_an_update_takes_up_while_the_engine_drains_is_left_to_the_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-565, DL-526, DL-429, DL-566: the update applies and finishes while the lifecycle is
    DRAINING, `k`'s stop still pending. It chooses `rerun` for `w` and launches nothing, then or
    once the drain has ended: `w` recovers as `v` does, a watch live when the drain began, with
    its attempt open, no outcome and one `dispatch`. Only the open attempt's stop differs:
    `update_stop` for `w`, none for `v`, and a watch's recovery does not read it. The restart
    takes `v` up under its run id. It replaces `w`, which the update changed since its
    dispatch: `w`'s attempt is closed with plan `rerun` and a new attempt of its run watches
    under the applied definition. Each completes once its file qualifies."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_drained_update(tmp_path, monkeypatch, "current", launches))
    assert seen["draining"] == ("DRAINING", True, ["j", "k"])
    assert seen["decisions"] == [("w", True, "DRAINING", [])]
    assert seen["applied"] == ("DRAINING", False, 2, ["k"], ("RUNNING", 1))
    assert seen["stopped"] == ("STOPPED", "clean_shutdown", 2, [])
    assert seen["launches"] == []
    assert seen["stops"] == {"v": None, "w": "update_stop"}
    journal = _journal(tmp_path)
    _at, applied = _applied(journal)
    assert ["w", "rerun"] in applied["stopped"]
    for job in ("v", "w"):
        assert [d[1:] for d in _dispatches(journal, job)] == [(1, 1)]
        assert _of(journal, seen[job]) == []
    at = T0 + timedelta(minutes=10)
    restarted = asyncio.run(_restarted(tmp_path, at))
    assert restarted["up"] == (["j", "k", "v", "w"], {"v": "RUNNING", "w": "RUNNING"})
    journal = _journal(tmp_path)
    new = _replaced(journal, seen["w"])
    watches = [launch for launch in launches if launch[0] in ("v", "w")]
    assert sorted(watches) == sorted([("v", 1, seen["v"], OLD_S), ("w", 1, new, NEW_S)])
    assert restarted["done"] == {"v": ("SUCCESS", 1), "w": ("SUCCESS", 1)}
    for attempt in (seen["v"], new):
        assert [(kind, what) for _i, kind, what in _of(journal, attempt)] == [
            ("outcome", "natural"),
            ("follow_up", "complete"),
        ]


def test_a_snapshot_s_watch_change_is_read_and_written_while_its_watch_is_older(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-594: a snapshot's `open.watch_changes` maps a job to the seq of a `config applied`
    that changed it. It is read when an open attempt of the job is older than that seq and the
    seq is not above the snapshot's, else the snapshot is refused by name. It is written again
    only while the job's open attempt is older than it."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_drained_update(tmp_path, monkeypatch, "current", launches))
    with closing(open_reader(tmp_path / "run")) as reader:
        saved = reader.latest_snapshot()
        assert saved is not None
        [change] = [
            seq
            for seq, record in reader.read_kind("config", 0, saved.seq)
            if "w" in record.payload.get("changed", [])
        ]
    raw = decode(saved.data)
    assert isinstance(raw, dict)
    raw["open"]["watch_changes"] = {"w": change}
    read = decode_snapshot(saved.seq, canonical_bytes(raw), where="snapshot")
    assert read.open.watch_changes == {"w": change}
    assert read.open.to_payload()["watch_changes"] == {"w": change}
    read.open.attempts[seen["w"]] = replace(read.open.attempts[seen["w"]], seq=change + 1)
    assert "watch_changes" not in read.open.to_payload()
    for malformed, reason in [
        (None, "names no earlier open attempt"),
        ({"w": True}, "names no earlier open attempt"),
        ({"missing": change}, "names no earlier open attempt"),
        ({"w": saved.seq + 1}, "lies beyond its sequence"),
    ]:
        raw["open"]["watch_changes"] = malformed
        with pytest.raises(StoredStateRefused, match=reason):
            decode_snapshot(saved.seq, canonical_bytes(raw), where="snapshot")


def test_a_watch_an_update_closes_while_the_engine_drains_is_closed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-565, DL-526: the update removes `w` and applies while the lifecycle is DRAINING. `w`
    is closed once with no plan, between `config applied` and the shutdown record, and is not
    launched, by the drain or by the restart; `v` is left open for the restart."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_drained_update(tmp_path, monkeypatch, "removed", launches))
    assert seen["decisions"] == [("w", False, "DRAINING", [])]
    assert seen["stopped"] == ("STOPPED", "clean_shutdown", 2, [])
    assert seen["launches"] == []
    journal = _journal(tmp_path)
    applied, body = _applied(journal)
    assert ["w", "none"] in body["stopped"]
    ended = _of(journal, seen["w"])
    assert [(kind, what) for _i, kind, what in ended] == [
        ("outcome", "stopped"),
        ("follow_up", "none"),
    ]
    shutdown = _shutdown_at(journal)
    assert all(applied < i < shutdown for i, _kind, _what in ended)
    assert _of(journal, seen["v"]) == []

    async def restart() -> list[str]:
        engine = await _resume(tmp_path, T0 + timedelta(minutes=10), "stable")
        try:
            await engine.run_until_quiescent(T0 + timedelta(minutes=10))
            return sorted(engine.live_jobs())
        finally:
            await engine.shutdown()
            _close(engine)

    assert asyncio.run(restart()) == ["j", "k", "v"]
    assert [launch[:3] for launch in launches if launch[0] in ("v", "w")] == [("v", 1, seen["v"])]


def test_a_watch_whose_run_ends_at_an_application_during_a_drain_is_closed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-565, DL-526: `w`'s `term_run_time` deadline falls at the instant the update applies,
    while the lifecycle is DRAINING. `config applied` chooses `rerun` while `w`'s run is live;
    the time advance after it ends the run. The decision at the launch then closes the watch
    once with no plan, between `config applied` and the shutdown record: the drain leaves no
    open attempt for a run that has ended."""
    _Procs(monkeypatch)
    launches = _launches(monkeypatch)
    seen = asyncio.run(_drained_update(tmp_path, monkeypatch, "deadline", launches))
    assert seen["due"] == "RUNNING"
    assert seen["decisions"] == [("w", True, "DRAINING", [])]
    assert seen["applied"] == ("DRAINING", False, 2, ["k"], ("TERMINATED", 1))
    assert seen["stopped"] == ("STOPPED", "clean_shutdown", 2, [])
    assert seen["launches"] == [] and "w" not in seen["stops"]
    journal = _journal(tmp_path)
    applied, body = _applied(journal)
    assert ["w", "rerun"] in body["stopped"]
    ended = _of(journal, seen["w"])
    assert [(kind, what) for _i, kind, what in ended] == [
        ("outcome", "stopped"),
        ("follow_up", "none"),
    ]
    shutdown = _shutdown_at(journal)
    assert all(applied < i < shutdown for i, _kind, _what in ended)
