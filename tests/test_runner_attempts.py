"""The attempt and engine lifecycle tiers (src/dsl41/runner_attempts.py), against fakes.

The pure parts get a test per row: the `status.json` translation, the recorded group, the oracle
mapping and the interruption rule's plans. The tiers run on one executor with a fake `Processes`
and a fake `EngineEffects` that write one ordered log. A stop asks the wrapper and returns; the
wrapper's record or its exit with none ends the attempt (DL-576). Assertions are on the log's
order, never on elapsed time.

The last test runs every tier scenario into a private hits directory and checks that the tiers
alone reach every coverage item of both charts but one, which it names with its reason.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
import json
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from dsl41.engine_charts import (
    ATTEMPT,
    ENGINE_LIFECYCLE,
    ENGINE_DEATH,
    ENGINE_STOP,
    QUARANTINED,
    UPDATE_STOP,
    WRAPPER_LOST,
    AttemptOutcome,
    DrainRequest,
    outcome_of,
)
from dsl41.ir import Semantics
from dsl41.runner_adapters import Failed, Terminated
from dsl41.runner_attempts import (
    DISPATCH,
    MAX_ATTEMPTS_PER_RUN,
    FEED_STATUS,
    HOLD_INPUT,
    ORACLE_KILL,
    SET_ON_HOLD,
    AttemptTier,
    EngineTier,
    FollowUp,
    FollowUpStep,
    Interrupted,
    Replacement,
    attempt_id,
    exit_record_from_status,
    follow_up_plan,
    oracle_input_for,
)
from dsl41.runner_journal import is_valid_run_id
from dsl41.state_machine import HITS_ENV, coverage_items

#: the graces of the scenarios and the time of a stop request
GRACE_TERM, GRACE_KILL = 10.0, 5.0
REQUEST = DrainRequest(now=100.0, grace_term_s=GRACE_TERM, grace_kill_s=GRACE_KILL)
SECOND = DrainRequest(now=103.0, grace_term_s=GRACE_TERM, grace_kill_s=GRACE_KILL)
STARTED = "2026-10-30T01:00:00+00:00"
ENDED_AT = "2026-10-30T01:00:05+00:00"


def spawn(pgid: int) -> dict[str, Any]:
    """A `spawn.json` naming the command group `pgid`."""
    return {
        "version": 1,
        "command_pid": pgid,
        "command_pgid": pgid,
        "command_start_time": f"ticks:{pgid}",
        "started_at": STARTED,
    }


def exited(code: int) -> dict[str, Any]:
    return {"version": 1, "outcome": "exited", "exit_code": code, "ended_at": ENDED_AT}


def signaled(sig: int) -> dict[str, Any]:
    return {"version": 1, "outcome": "signaled", "signal": sig, "ended_at": ENDED_AT}


OBSERVED = {"outcome": "signaled", "signal": 15}
PARENT_LOST = {"outcome": "terminated", "cause": "parent lost", "observed": OBSERVED}
SPAWN_FAILED_STATUS = {"outcome": "spawn_failed", "error": "No such file: /in"}
#: the stop of a wrapper that started no command: it came while the job's files opened (DL-575)
NOT_STARTED = {"outcome": "terminated", "cause": "parent lost", "observed": None}
KILLED_UNSTARTED = {"outcome": "terminated", "cause": "kill requested", "observed": None}
#: a stop a `kill` line started, the command's own end inside `observed` (DL-575)
KILL_REQUESTED = {"outcome": "terminated", "cause": "kill requested", "observed": OBSERVED}
RECORD_FAILED = {
    "outcome": "terminated",
    "cause": "spawn record write failed ([Errno 28] No space left on device); killed",
    "observed": OBSERVED,
}


# ---- the translation table: one test per row


@pytest.mark.parametrize(
    ("status", "stopping", "terminated_by", "launched", "kind", "cause"),
    [
        pytest.param(exited(3), False, None, True, "natural", None, id="exited"),
        pytest.param(exited(0), True, "stop", True, "stopped", UPDATE_STOP, id="exit_of_stop"),
        pytest.param(signaled(9), False, None, True, "natural", None, id="signal_from_outside"),
        pytest.param(signaled(15), True, "stop", True, "stopped", UPDATE_STOP, id="signal_of_stop"),
        pytest.param(PARENT_LOST, False, "lifeline", True, "stopped", "lifeline", id="lifeline"),
        # a stop's outcome is the first cause the engine recorded, whatever the record says
        pytest.param(PARENT_LOST, True, "stop", True, "stopped", UPDATE_STOP, id="closed_pipe"),
        pytest.param(NOT_STARTED, True, "stop", False, "stopped", UPDATE_STOP, id="unstarted"),
        pytest.param(KILL_REQUESTED, True, "stop", True, "stopped", UPDATE_STOP, id="kill_line"),
        pytest.param(
            KILLED_UNSTARTED, True, "stop", False, "stopped", UPDATE_STOP, id="unstarted_kill"
        ),
        # a kill line is written only for a stop: a restart that recorded none reads it as one
        pytest.param(
            KILL_REQUESTED, False, "stop", True, "stopped", ORACLE_KILL, id="kill_at_restart"
        ),
        pytest.param(SPAWN_FAILED_STATUS, False, "wrapper", False, "spawn_failed", None, id="sf"),
        pytest.param(RECORD_FAILED, False, "wrapper", True, "spawn_failed", None, id="record"),
    ],
)
def test_a_status_record_translates_to_its_exit_record_and_outcome(
    status: dict[str, Any],
    stopping: bool,
    terminated_by: str | None,
    launched: bool,
    kind: str,
    cause: str | None,
) -> None:
    record = exit_record_from_status(status, stop_in_progress=stopping, spawn=spawn(7))
    assert (record.terminated_by, record.launched) == (terminated_by, launched)
    assert record.wrapper_outcome == status["outcome"]
    assert record.started_at == STARTED and record.ended_at == status.get("ended_at")
    outcome = outcome_of(record, UPDATE_STOP if stopping else None)
    assert (outcome.kind, outcome.cause, outcome.record) == (kind, cause, record)


def test_a_record_keeps_the_wrappers_evidence() -> None:
    lost = exit_record_from_status(RECORD_FAILED, stop_in_progress=False)
    assert lost.observed == OBSERVED and lost.cause == RECORD_FAILED["cause"]
    assert lost.started_at is None  # no spawn.json: no start time
    failed = exit_record_from_status(SPAWN_FAILED_STATUS, stop_in_progress=False)
    assert failed.error == "No such file: /in" and failed.observed is None
    code = exit_record_from_status(exited(7), stop_in_progress=False)
    assert (code.exit_code, code.signal, code.cause, code.error) == (7, None, None, None)
    sig = exit_record_from_status(signaled(9), stop_in_progress=True)
    assert (sig.exit_code, sig.signal) == (None, 9)


def test_a_record_the_wrapper_never_writes_stays_natural_and_maps_as_the_adapter_does() -> None:
    """A malformed record is natural, so nothing reruns it, and its oracle input is the adapter's
    truthful FAILURE or TERMINATED."""
    odd: list[tuple[dict[str, Any], type]] = [
        ({"outcome": "exited", "exit_code": "7"}, Failed),
        ({"outcome": "vanished"}, Failed),
        ({"outcome": ["exited"]}, Failed),
        ({"outcome": "terminated", "cause": "someone else"}, Terminated),
        ({"outcome": "signaled", "ended_at": 5}, Terminated),
    ]
    for status, result in odd:
        record = exit_record_from_status(status, stop_in_progress=False)
        assert record.terminated_by is None and record.ended_at is None
        outcome = outcome_of(record, None)
        assert outcome.kind == "natural"
        assert isinstance(oracle_input_for(outcome), result), status


# ---- what the oracle is told


def test_each_outcome_feeds_the_oracle_what_the_adapter_maps() -> None:
    natural = AttemptOutcome(
        "natural", record=exit_record_from_status(exited(3), stop_in_progress=False)
    )
    assert oracle_input_for(natural) == 3
    killed = exit_record_from_status(signaled(9), stop_in_progress=False)
    assert oracle_input_for(AttemptOutcome("natural", record=killed)) == Terminated(
        "killed by signal 9"
    )
    for shape in (
        AttemptOutcome("spawn_failed", error="EMFILE"),
        outcome_of(exit_record_from_status(RECORD_FAILED, stop_in_progress=False), None),
    ):
        assert oracle_input_for(shape) == Failed("wrapper_spawn_failed")
    assert oracle_input_for(AttemptOutcome("stopped", cause=ENGINE_STOP)) is None
    assert oracle_input_for(AttemptOutcome("unobservable")) is None
    with pytest.raises(AssertionError):
        oracle_input_for(AttemptOutcome("natural"))


# ---- the interruption rule's plans

STOPPED = AttemptOutcome(
    "stopped",
    cause=UPDATE_STOP,
    record=exit_record_from_status(signaled(15), stop_in_progress=True, spawn=spawn(7)),
)


#: the interrupted attempt's run id, and the one the plan mints for its replacement (DL-118)
RUN_ID = "5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10"
NEXT_ID = "0f6a8f4c-1c2d-4b5e-8f90-a1b2c3d4e5f6"


def _plan(outcome: AttemptOutcome = STOPPED, **changes: Any) -> FollowUp:
    facts: dict[str, Any] = {
        "job": "emea.ledger_post",
        "run_number": 3,
        "attempt": 1,
        "in_catalog": True,
        "live_run": (3, "RUNNING"),
        "marked": False,
        "run_id": RUN_ID,
        "mint": lambda: NEXT_ID,
    }
    return follow_up_plan(outcome, **{**facts, **changes})


def test_an_interrupted_idempotent_job_reruns_the_same_run_under_the_next_attempt_id() -> None:
    plan = _plan()
    assert plan == FollowUp("rerun", (FollowUpStep(DISPATCH, Replacement(NEXT_ID, 2)),))
    assert _plan(AttemptOutcome("unobservable"), attempt=2).steps[0].detail == (
        Replacement(NEXT_ID, 3)
    )
    # the replacement's identity is a fresh uuid4 unless the caller mints it (DL-118)
    minted = (
        follow_up_plan(
            STOPPED,
            job="j",
            run_number=1,
            attempt=1,
            in_catalog=True,
            live_run=(1, "RUNNING"),
            marked=False,
        )
        .steps[0]
        .detail
    )
    assert is_valid_run_id(minted.run_id) and minted.ordinal == 2


def test_an_interrupted_marked_job_is_failure_interrupted_then_held_with_its_evidence() -> None:
    """One step: the FAILURE `interrupted` that holds the job in the same oracle transition
    (Astra B1), with the evidence; `HOLD_INPUT` is what it feeds."""
    plan = _plan(marked=True)
    evidence = Interrupted(
        "emea.ledger_post.3.1", "stopped", UPDATE_STOP, STARTED, ENDED_AT, 15, None, None, RUN_ID
    )
    assert plan == FollowUp("hold", (FollowUpStep(SET_ON_HOLD, evidence),))
    assert HOLD_INPUT == Failed("interrupted")
    unseen = _plan(AttemptOutcome("unobservable", cause=ENGINE_STOP), marked=True).steps[0]
    assert unseen.detail == Interrupted(
        "emea.ledger_post.3.1", "unobservable", ENGINE_STOP, None, None, None, None, None, RUN_ID
    )


@pytest.mark.parametrize(
    ("observed", "signal_", "exit_code"),
    [
        ({"outcome": "signaled", "signal": 15}, 15, None),
        ({"outcome": "exited", "exit_code": 143}, None, 143),
    ],
    ids=["observed_signal", "observed_exit"],
)
def test_held_evidence_takes_the_exit_the_wrapper_observed_after_its_own_kill(
    observed: dict[str, Any], signal_: int | None, exit_code: int | None
) -> None:
    status = {**PARENT_LOST, "observed": observed}
    lifeline = outcome_of(exit_record_from_status(status, stop_in_progress=False), None)
    evidence = _plan(lifeline, marked=True).steps[0].detail
    assert (evidence.kind, evidence.cause) == ("stopped", "lifeline")
    assert (evidence.signal, evidence.exit_code) == (signal_, exit_code)


def test_the_fourth_attempt_reruns_and_the_fifth_is_held_naming_the_limit() -> None:
    assert MAX_ATTEMPTS_PER_RUN == 5
    assert _plan(attempt=4) == FollowUp("rerun", (FollowUpStep(DISPATCH, Replacement(NEXT_ID, 5)),))
    held = _plan(attempt=5)
    assert held.kind == "hold" and len(held.steps) == 1
    assert held.steps[0].detail == Interrupted(
        "emea.ledger_post.3.5", "stopped", UPDATE_STOP, STARTED, ENDED_AT, 15, None, 5, RUN_ID
    )
    assert _plan(attempt=6).kind == "hold"


def test_a_removed_job_gets_no_follow_up() -> None:
    assert _plan(in_catalog=False) == FollowUp("none")
    assert _plan(in_catalog=False, marked=True) == FollowUp("none")


def test_an_oracle_kill_gets_no_follow_up_whatever_the_row_says() -> None:
    """Opus 1: the oracle ended the run itself, so a row put back to RUNNING by a CHANGE_STATUS
    inside the ladder's window never turns the kill into a relaunch."""
    killed = AttemptOutcome("stopped", cause=ORACLE_KILL)
    assert _plan(killed, live_run=(3, "RUNNING")) == FollowUp("none")
    assert _plan(killed, marked=True, live_run=(3, "STARTING")) == FollowUp("none")


def test_a_run_the_oracle_ended_or_a_later_run_gets_no_follow_up() -> None:
    assert _plan(live_run=(3, "TERMINATED")) == FollowUp("none")
    assert _plan(live_run=None, marked=True) == FollowUp("none")
    assert _plan(live_run=(4, "RUNNING")) == FollowUp("none")


def test_a_starting_run_counts_as_live() -> None:
    assert _plan(live_run=(3, "STARTING")).kind == "rerun"


def test_a_natural_exit_and_both_spawn_failures_complete() -> None:
    natural = AttemptOutcome(
        "natural", record=exit_record_from_status(exited(0), stop_in_progress=False)
    )
    assert _plan(natural) == FollowUp("complete", (FollowUpStep(FEED_STATUS, 0),))
    assert _plan(natural, in_catalog=False, live_run=None).kind == "complete"
    for shape in (
        outcome_of(exit_record_from_status(SPAWN_FAILED_STATUS, stop_in_progress=False), None),
        outcome_of(exit_record_from_status(RECORD_FAILED, stop_in_progress=False), None),
    ):
        assert _plan(shape) == FollowUp(
            "complete", (FollowUpStep(FEED_STATUS, Failed("wrapper_spawn_failed")),)
        )


def test_a_schedule_halt_completes_an_attempt_that_would_rerun() -> None:
    natural = AttemptOutcome(
        "natural", record=exit_record_from_status(exited(7), stop_in_progress=False)
    )
    retry = Semantics(n_retrys=1)
    assert _plan(natural, cmd_semantics=retry).kind == "rerun"
    assert _plan(natural, cmd_semantics=retry, schedule_halted=True) == FollowUp(
        "complete", (FollowUpStep(FEED_STATUS, 7),)
    )
    assert _plan(AttemptOutcome("unobservable"), schedule_halted=True) == FollowUp(
        "complete", (FollowUpStep(FEED_STATUS, Failed("interrupted")),)
    )
    assert _plan(marked=True, schedule_halted=True).kind == "hold"


def test_a_step_is_marked_done_with_its_transaction() -> None:
    step = _plan().steps[0]
    assert step.done_seq is None and step.done(41) == FollowUpStep(DISPATCH, step.detail, 41)


def test_the_attempt_id() -> None:
    assert attempt_id("emea.ledger_post", 3, 2) == "emea.ledger_post.3.2"


# ---- the fakes


@dataclass
class World:
    """The fake `Processes` and `EngineEffects`: one ordered log of what the tiers asked."""

    log: list[tuple[Any, ...]] = field(default_factory=list)

    def stop(self, attempt: str, cause: str) -> None:
        self.log.append(("stop", attempt, cause))

    def end_lost(self, attempt: str) -> None:
        self.log.append(("end_lost", attempt))

    def record_outcome(self, attempt: str, outcome: AttemptOutcome) -> None:
        self.log.append(("outcome", attempt, outcome.kind, outcome.cause))

    def journal_draining(self) -> None:
        self.log.append(("journal_draining",))

    def cancel_watchers(self) -> None:
        self.log.append(("cancel_watchers",))

    def arm_abort_deadline(self, deadline: float) -> None:
        self.log.append(("arm_abort_deadline", deadline))

    def record_clean_shutdown(self) -> None:
        self.log.append(("clean_shutdown",))

    def record_unclean_shutdown(self, unsettled: tuple[str, ...]) -> None:
        self.log.append(("unclean_shutdown", unsettled))

    def journal_shutdown_during_startup(self) -> None:
        self.log.append(("shutdown_during_startup",))

    def exit_process(self, code: int) -> None:
        self.log.append(("exit", code))

    def since(self, mark: int) -> list[tuple[Any, ...]]:
        return self.log[mark:]


def _tiers(world: World) -> tuple[AttemptTier, EngineTier]:
    """The two tiers on one executor."""
    attempts = AttemptTier(world)
    return attempts, EngineTier(world, attempts)


def _running(attempts: AttemptTier, job: str, pgid: int) -> str:
    attempt = attempts.dispatch(attempt_id(job, 1, 1))
    attempts.spawn_recorded(attempt, spawn(pgid))
    return attempt


# ---- the attempt tier: a stop asks the wrapper, and the wrapper's exit ends it (DL-576)


def test_a_drain_with_no_attempt_shuts_down_clean_at_once() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    engine.stop_requested(REQUEST)
    assert world.log == [
        ("journal_draining",),
        ("cancel_watchers",),
        ("arm_abort_deadline", 120.0),
        ("clean_shutdown",),
        ("exit", 0),
    ]
    assert engine.state == "STOPPED" and engine.deadline == 120.0
    engine.abort_deadline()  # the deadline's timer was never cancelled: STOPPED ignores it
    assert engine.state == "STOPPED" and len(world.log) == 5


def test_a_drain_with_one_attempt_asks_its_wrapper_and_ends_clean_at_its_record() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    job = _running(attempts, "j", 7)
    engine.stop_requested(REQUEST)
    assert engine.state == "DRAINING" and attempts.state(job) == "STOPPING"
    assert world.log == [
        ("journal_draining",),
        ("stop", job, ENGINE_STOP),
        ("cancel_watchers",),
        ("arm_abort_deadline", 120.0),
    ]
    # the wrapper's record of the closed pipe: the outcome is the engine's own first cause
    attempts.status_recorded(job, PARENT_LOST)
    assert world.since(4) == [("outcome", job, "stopped", ENGINE_STOP)]
    # ended, its plan not done: the drain does not settle
    assert engine.state == "DRAINING" and attempts.unsettled() == (job,)
    attempts.plan_done(job)
    assert world.since(5) == [("clean_shutdown",), ("exit", 0)]
    assert engine.state == "STOPPED" and attempts.unsettled() == ()


def test_a_drain_with_twenty_attempts_asks_every_wrapper_at_once_and_waits_for_none() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    jobs = [_running(attempts, f"j{n}", 100 + n) for n in range(20)]
    engine.stop_requested(REQUEST)
    assert [e for e in world.log if e[0] == "stop"] == [("stop", job, ENGINE_STOP) for job in jobs]
    assert engine.state == "DRAINING" and attempts.unsettled() == tuple(jobs)
    for job in jobs:
        assert engine.state == "DRAINING"
        attempts.status_recorded(job, signaled(signal.SIGTERM))
        attempts.plan_done(job)
    assert world.log[-2:] == [("clean_shutdown",), ("exit", 0)]


def test_a_kill_line_record_ends_the_attempt_with_the_stops_cause() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = _running(attempts, "j", 7)
    attempts.stop(job, ORACLE_KILL)
    attempts.status_recorded(job, KILL_REQUESTED)
    outcome = attempts.outcome(job)
    assert outcome is not None and (outcome.kind, outcome.cause) == ("stopped", ORACLE_KILL)
    assert outcome.record is not None and outcome.record.observed == OBSERVED
    assert world.log == [("stop", job, ORACLE_KILL), ("outcome", job, "stopped", ORACLE_KILL)]


def test_a_command_that_exits_0_during_a_stop_ends_with_the_stops_cause() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = _running(attempts, "j", 7)
    attempts.stop(job, UPDATE_STOP)
    attempts.status_recorded(job, exited(0))
    assert world.log[-1] == ("outcome", job, "stopped", UPDATE_STOP)


def test_a_spawn_record_while_stopping_keeps_the_pid_and_asks_nothing_more() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.stop(job, ENGINE_STOP)  # before the wrapper wrote spawn.json
    attempts.spawn_recorded(job, spawn(7))
    attempts.spawn_recorded(job, spawn(7))  # a second sight posts nothing
    assert attempts.state(job) == "STOPPING" and attempts.spawn(job) == spawn(7)
    assert world.log == [("stop", job, ENGINE_STOP)]
    attempts.status_recorded(job, PARENT_LOST)
    assert world.log[-1] == ("outcome", job, "stopped", ENGINE_STOP)


@pytest.mark.parametrize("state", ["SPAWNING", "RUNNING", "STOPPING"])
def test_a_wrapper_that_exits_with_no_record_has_its_command_ended_and_is_unobservable(
    state: str,
) -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = attempts.dispatch(attempt_id("j", 1, 1))
    if state != "SPAWNING":
        attempts.spawn_recorded(job, spawn(7))
    if state == "STOPPING":
        attempts.stop(job, UPDATE_STOP)
    mark = len(world.log)
    attempts.wrapper_exited(job, None)
    cause = UPDATE_STOP if state == "STOPPING" else WRAPPER_LOST
    assert world.since(mark) == [("end_lost", job), ("outcome", job, "unobservable", cause)]


def test_a_wrapper_gone_posts_a_spawn_record_it_left_first() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.wrapper_exited(job, spawn(7))
    assert attempts.spawn(job) == spawn(7)
    assert world.log == [("end_lost", job), ("outcome", job, "unobservable", WRAPPER_LOST)]


def test_a_spawn_failure_ends_the_attempt_before_and_during_a_stop() -> None:
    world = World()
    attempts, _ = _tiers(world)
    first = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.spawn_failed(first, "wrapper spawn failed")
    second = attempts.dispatch(attempt_id("j", 1, 2))
    attempts.stop(second, UPDATE_STOP)
    attempts.spawn_failed(second, None)
    assert world.log == [
        ("outcome", first, "spawn_failed", None),
        ("stop", second, UPDATE_STOP),
        ("outcome", second, "spawn_failed", None),
    ]


def test_a_record_with_no_spawn_json_ends_the_attempt_from_spawning() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.status_recorded(job, RECORD_FAILED)
    assert world.log == [("outcome", job, "spawn_failed", None)]


def test_a_natural_exit_while_running_is_natural_and_nothing_is_looked_for() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = _running(attempts, "j", 7)
    attempts.status_recorded(job, exited(3))
    assert world.log == [("outcome", job, "natural", None)]
    attempts.plan_done(job)
    assert attempts.unsettled() == ()


def test_an_ended_attempt_ignores_every_later_observation() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.stop(job, UPDATE_STOP)
    attempts.wrapper_exited(job, None)
    mark = len(world.log)
    attempts.spawn_failed(job, None)
    attempts.spawn_recorded(job, spawn(7))
    attempts.stop(job, UPDATE_STOP)
    attempts.engine_died(job)
    attempts.status_recorded(job, exited(1))
    attempts.wrapper_exited(job, None)
    # only the second wrapper report asks for the marker's processes; the chart ignores the rest
    assert world.since(mark) == [("end_lost", job)] and attempts.state(job) == "ENDED"
    assert attempts.outcome(job) == AttemptOutcome("unobservable", cause=UPDATE_STOP)
    assert [r.exit_code for r in attempts.late_records[job]] == [1]


def test_a_second_stop_keeps_the_first_cause_and_asks_the_wrapper_once() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = _running(attempts, "j", 7)
    attempts.stop(job, UPDATE_STOP)
    attempts.stop_all(ENGINE_STOP)
    assert world.log == [("stop", job, UPDATE_STOP)]
    attempts.status_recorded(job, signaled(signal.SIGTERM))
    outcome = attempts.outcome(job)
    assert outcome is not None and outcome.cause == UPDATE_STOP


def test_a_repeated_spawn_failure_or_replay_done_posts_nothing() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    engine.replay_done()
    assert engine.state == "RUNNING"
    job = _running(attempts, "j", 7)
    attempts.spawn_failed(job, "late")  # spawn.json was seen: the spawn did not fail
    assert attempts.state(job) == "RUNNING" and world.log == []


def test_an_ended_attempt_is_settled_only_once_its_plan_is_done() -> None:
    attempts = AttemptTier(World())
    job = attempts.dispatch(attempt_id("j", 1, 1))
    attempts.spawn_failed(job, None)
    assert attempts.state(job) == "ENDED" and attempts.unsettled() == (job,)
    attempts.plan_done(job)  # no engine tier listens: nothing else happens
    assert attempts.unsettled() == ()


def test_an_attempt_whose_plan_is_not_done_cannot_be_forgotten() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    job = _running(attempts, "j", 7)
    engine.stop_requested(REQUEST)
    attempts.status_recorded(job, signaled(signal.SIGTERM))  # ended, its plan not done
    with pytest.raises(ValueError, match="its plan is not done"):
        attempts.forget(job)
    assert attempts.unsettled() == (job,) and engine.state == "DRAINING"
    attempts.plan_done(job)
    assert engine.state == "STOPPED"
    attempts.forget(job)
    assert attempts.unsettled() == () and not attempts.knows(job)
    with pytest.raises(KeyError, match="no attempt"):
        attempts.stop(job, UPDATE_STOP)


# ---- the engine tier


def test_a_stop_request_during_startup_journals_it_and_exits_0() -> None:
    world = World()
    attempts, engine = _tiers(world)
    assert engine.state == "STARTING"
    engine.stop_requested(REQUEST)
    assert world.log == [("shutdown_during_startup",), ("exit", 0)]
    engine.replay_done()  # the replay finishes before the process exits: ignored
    engine.stop_requested(SECOND)
    assert engine.state == "STOPPED" and len(world.log) == 2 and engine.deadline is None


def test_the_deadline_ends_a_drain_unclean_with_the_unsettled_attempts() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    jobs = [_running(attempts, f"j{n}", 10 + n) for n in range(2)]
    engine.stop_requested(REQUEST)
    engine.abort_deadline()
    assert world.log[-2:] == [("unclean_shutdown", tuple(jobs)), ("exit", 0)]
    attempts.status_recorded(jobs[0], exited(0))  # a record after the exit was asked for
    assert engine.state == "STOPPED" and world.log[-1] == (
        "outcome",
        jobs[0],
        "stopped",
        ENGINE_STOP,
    )


def test_a_second_stop_request_moves_the_deadline_to_now() -> None:
    world = World()
    attempts, engine = _tiers(world)
    engine.replay_done()
    job = _running(attempts, "j", 7)
    engine.stop_requested(REQUEST)
    mark = len(world.log)
    engine.stop_requested(SECOND)
    assert world.since(mark) == [("arm_abort_deadline", 103.0)]
    assert engine.deadline == 103.0 and engine.state == "DRAINING"
    engine.abort_deadline()
    assert world.log[-2:] == [("unclean_shutdown", (job,)), ("exit", 0)]


# ---- a restart's attempts (spec-restart, DL-433)


def test_an_engine_death_ends_an_open_attempt_from_any_state() -> None:
    """spec-restart ss4: with no record the attempt ended with the engine that ran it,
    `unobservable` with the cause of its first stop, else `engine_death`, from SPAWNING, RUNNING
    and STOPPING alike. An ended attempt ignores a later engine death."""
    world = World()
    attempts, _ = _tiers(world)
    spawning = attempts.dispatch(attempt_id("a", 1, 1))
    running = _running(attempts, "b", 7)
    stopping = _running(attempts, "c", 8)
    attempts.stop(stopping, ENGINE_STOP)  # the stop outlived the engine that sent it
    for attempt in (spawning, running, stopping):
        attempts.engine_died(attempt)
    attempts.engine_died(running)
    assert world.log == [
        ("stop", stopping, ENGINE_STOP),
        ("outcome", spawning, "unobservable", ENGINE_DEATH),
        ("outcome", running, "unobservable", ENGINE_DEATH),
        ("outcome", stopping, "unobservable", ENGINE_STOP),
    ]


def test_a_quarantined_attempt_keeps_the_outcome_the_restart_gives() -> None:
    world = World()
    attempts, _ = _tiers(world)
    job = _running(attempts, "j", 7)
    given = AttemptOutcome("unobservable", cause=QUARANTINED, note="status.json names run x")
    attempts.engine_died(job, given)
    assert attempts.outcome(job) == given
    assert world.log == [("outcome", job, "unobservable", QUARANTINED)]


def test_a_quarantine_holds_the_job_whatever_its_marking_with_the_reason() -> None:
    """spec-restart ss7: `quarantined` forces the hold where the job would rerun, and the
    evidence carries the reason; the oracle's own end still stands."""
    outcome = AttemptOutcome("unobservable", cause=QUARANTINED, note="scan failed: EIO (pids 9)")
    common: dict[str, Any] = dict(
        job="j", run_number=3, attempt=1, in_catalog=True, marked=False, run_id="r"
    )
    plan = follow_up_plan(outcome, live_run=(3, "RUNNING"), quarantined=outcome.note, **common)
    assert plan.kind == "hold"
    assert plan.steps[0].detail.note == "scan failed: EIO (pids 9)"
    assert plan.steps[0].detail.cause == QUARANTINED
    ended = follow_up_plan(outcome, live_run=(3, "SUCCESS"), quarantined=outcome.note, **common)
    assert ended.kind == "none"


# ---- the charts' coverage through the tiers alone

TIER_SCENARIOS: list[Callable[[], None]] = [
    test_a_drain_with_no_attempt_shuts_down_clean_at_once,
    test_a_drain_with_one_attempt_asks_its_wrapper_and_ends_clean_at_its_record,
    test_a_drain_with_twenty_attempts_asks_every_wrapper_at_once_and_waits_for_none,
    test_a_kill_line_record_ends_the_attempt_with_the_stops_cause,
    test_a_spawn_record_while_stopping_keeps_the_pid_and_asks_nothing_more,
    *(
        partial(
            test_a_wrapper_that_exits_with_no_record_has_its_command_ended_and_is_unobservable, s
        )
        for s in ("SPAWNING", "RUNNING", "STOPPING")
    ),
    test_a_spawn_failure_ends_the_attempt_before_and_during_a_stop,
    test_a_record_with_no_spawn_json_ends_the_attempt_from_spawning,
    test_a_natural_exit_while_running_is_natural_and_nothing_is_looked_for,
    test_an_ended_attempt_ignores_every_later_observation,
    test_a_second_stop_keeps_the_first_cause_and_asks_the_wrapper_once,
    test_a_stop_request_during_startup_journals_it_and_exits_0,
    test_the_deadline_ends_a_drain_unclean_with_the_unsettled_attempts,
    test_a_second_stop_request_moves_the_deadline_to_now,
    test_an_engine_death_ends_an_open_attempt_from_any_state,
]

#: The one coverage item the tiers never reach, and why: the engine tier posts
#: `all_attempts_settled` only while it reads DRAINING, so STOPPED never meets it. The session's
#: gate takes this item from the chart's own completeness test (tests/test_engine_charts.py).
UNREACHABLE_FROM_THE_TIERS = {("engine_lifecycle", "ignored", "STOPPED", "all_attempts_settled")}


def test_the_tiers_alone_reach_every_coverage_item_of_both_charts_but_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = tmp_path / "hits"
    hits.mkdir()
    monkeypatch.setenv(HITS_ENV, str(hits))
    for scenario in TIER_SCENARIOS:
        scenario()
    seen = {
        (r["machine"], r["kind"], r["id"], r["detail"])
        for path in hits.glob("hits-*.jsonl")
        for r in map(json.loads, path.read_text(encoding="utf-8").splitlines())
    }
    missed = set()
    for chart in (ENGINE_LIFECYCLE, ATTEMPT):
        required, forbidden = coverage_items(chart)
        missed |= {(chart.name, *item) for item in required} - seen
        assert not {(chart.name, *item) for item in forbidden} & seen
    assert missed == UNREACHABLE_FROM_THE_TIERS


def test_every_chart_intent_has_a_tier_handler() -> None:
    """The closed chart alphabets all have effects in their owning tiers (DL-426)."""
    from dsl41 import engine_charts

    tree = ast.parse(inspect.getsource(engine_charts))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    for chart, handler in (
        (ATTEMPT, AttemptTier._perform),
        (ENGINE_LIFECYCLE, EngineTier._perform),
    ):
        pending = [action.__name__ for action in chart.actions.values()]
        seen: set[str] = set()
        emitted: set[str] = set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            for call in ast.walk(functions[name]):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                    continue
                if call.func.id == "Intent":
                    assert isinstance(call.args[0], ast.Name), ast.unparse(call)
                    emitted.add(getattr(engine_charts, call.args[0].id))
                elif call.func.id in functions:
                    pending.append(call.func.id)
        handled = {
            getattr(engine_charts, node.comparators[0].id)
            for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(handler))))
            if isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id == "name"
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.Eq)
            and isinstance(node.comparators[0], ast.Name)
        }
        assert emitted and emitted <= handled, (chart.name, emitted - handled)
