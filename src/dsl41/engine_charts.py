"""The engine lifecycle and the attempt as declared statecharts (docs/statechart-engine.md).

`ENGINE_LIFECYCLE` is the engine process: STARTING, RUNNING, DRAINING, STOPPED. `ATTEMPT` is one
dispatched run's process: SPAWNING, RUNNING, STOPPING, ENDED. The charts run on the engine's
executor, `ENGINE_KEY` for the one lifecycle instance and one instance per attempt.

An attempt instance is keyed by the attempt id, never by the job or the run: a late record of a
settled attempt must not reach its successor.

Events of the attempt: `spawn_recorded`, `spawn_failed`, `stop` (cause `oracle_kill`,
`engine_stop` or `update_stop`), `exit_recorded`, `wrapper_gone` and `engine_died`.
`wrapper_gone` means the wrapper exited without a record: one the engine killed before it had
the spec line, or one lost, whose command the tier ended first by its marker (DL-576).
`engine_died` is a restart's: the engine that ran the attempt died and its wrapper left no
record, so the attempt ended with that engine (spec-restart §4, DL-433).

The charts do no I/O and read no clock. A tier posts the events, with the time it read in the
payload, and carries out the `Intent`s an outcome reports. Both charts end in a final state, which
ignores every later event (statechart-engine ss10), so a late record or a second `abort_deadline`
needs no row.

Every stop uses one attempt path. A drain sends `stop` with cause `engine_stop` to every unsettled
attempt; an update sends `stop` with cause `update_stop` to the attempts of the jobs it touches.
The engine chart has no event for an update. The one `stop` intent asks the wrapper to stop its
command; the attempt then waits for the wrapper's exit, with no timer (DL-576).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from dsl41 import runner_wrapper as _wrapper
from dsl41.state_machine import (
    Context,
    Effects,
    Exclusion,
    Region,
    Row,
    State,
    Statechart,
    TimeEvent,
)

#: The key of the one lifecycle instance on the engine's executor.
ENGINE_KEY: Final = "engine"

# -- the engine's events

#: The replay of the WAL is done and the engine serves.
REPLAY_DONE: Final = "replay_done"
#: SIGTERM or `dsl41 engine stop`. The payload is a `DrainRequest`.
STOP_REQUESTED: Final = "stop_requested"
#: Every attempt is settled. The tier posts it only in DRAINING: when the last unsettled attempt
#: ends, or at once with none.
ALL_ATTEMPTS_SETTLED: Final = "all_attempts_settled"
#: The drain's deadline passed. The payload is the tuple of unsettled attempt ids.
ABORT_DEADLINE: Final = "abort_deadline"

# -- the attempt's events

#: `spawn.json` was seen.
SPAWN_RECORDED: Final = "spawn_recorded"
#: The spawn failed and the attempt never ran. The payload is the error text, or None.
SPAWN_FAILED: Final = "spawn_failed"
#: Stop the attempt. The payload is the cause: `ORACLE_KILL`, `ENGINE_STOP` or `UPDATE_STOP`.
STOP: Final = "stop"
#: The wrapper's record of the command's end. The payload is an `ExitRecord`.
EXIT_RECORDED: Final = "exit_recorded"
#: The wrapper exited and left no record. The payload is the cause of an attempt that took no
#: stop: `WRAPPER_LOST` for a wrapper the engine did not kill, whose command the tier ended by
#: its marker before it posts the event (DL-576).
WRAPPER_GONE: Final = "wrapper_gone"
#: A restart found the attempt open with no record: the engine that ran it died, and so did the
#: attempt (spec-restart §4, DL-433). The payload is None, or the `AttemptOutcome` the restart
#: gives it instead (a quarantine, ss7). What is left of its command is cleanup, never this
#: event's.
ENGINE_DIED: Final = "engine_died"

#: The causes of `stop`, and `WRAPPER_LOST`, the cause of an attempt whose wrapper the engine
#: did not kill exited with no record and no stop taken first. `ORACLE_KILL` is a stop the
#: oracle decided: a KILLJOB, a `term_run_time`, a run the oracle ended.
ORACLE_KILL: Final = "oracle_kill"
ENGINE_STOP: Final = "engine_stop"
UPDATE_STOP: Final = "update_stop"
WRAPPER_LOST: Final = "wrapper_lost"
#: The cause of an `unobservable` outcome an engine's death ended with no stop taken first
#: (spec-restart §4, DL-433).
ENGINE_DEATH: Final = "engine_death"
#: The cause of an `unobservable` outcome a restart could not read: its records name another run
#: or do not read, or its processes cannot be read (spec-restart §7, DL-433).
QUARANTINED: Final = "quarantined"

#: The `status.json` cause the wrapper writes for a stop a `kill` line started (DL-575): the
#: engine writes one only for an oracle kill (DL-576). The wrapper's own definition (DL-582).
KILL_REQUESTED: Final = _wrapper.KILL_CAUSE

#: The seconds the drain's deadline adds to the longest stop sequence and `grace_kill_s`.
DRAIN_MARGIN_S: Final = 5.0

# -- the intents: the named effects a tier carries out, in the order an outcome lists them

JOURNAL_DRAINING: Final = "journal_draining"
STOP_ATTEMPTS: Final = "stop_attempts"
CANCEL_WATCHERS: Final = "cancel_watchers"
ARM_ABORT_DEADLINE: Final = "arm_abort_deadline"
RECORD_CLEAN_SHUTDOWN: Final = "record_clean_shutdown"
RECORD_UNCLEAN_SHUTDOWN: Final = "record_unclean_shutdown"
EXIT_PROCESS: Final = "exit_process"
STOP_ATTEMPT: Final = "stop_attempt"
JOURNAL_SHUTDOWN_DURING_STARTUP: Final = "journal_shutdown_during_startup"
RECORD_OUTCOME: Final = "record_outcome"


@dataclass(frozen=True)
class Intent:
    """One named effect and what it needs. The tier carries it out."""

    name: str
    detail: Any = None


@dataclass(frozen=True)
class DrainRequest:
    """The payload of `stop_requested`: the time the tier read, the engine's two graces, and
    the longest KILLJOB sequence a wrapper may still run, `5(n-1)` seconds for a list of `n`
    signals (DL-462, DL-576)."""

    now: float
    grace_term_s: float
    grace_kill_s: float
    kill_s: float = 0.0


@dataclass
class Lifecycle:
    """The data of the lifecycle instance: the drain's deadline, once it has one."""

    deadline: float | None = None


@dataclass(frozen=True)
class ExitRecord:
    """The payload of `exit_recorded`: the wrapper's `status.json`, with no AutoSys status (the
    oracle computes it from the raw exit code). `terminated_by` is None for a command that ended
    by itself, `lifeline` or `stop` for a kill, `wrapper` when the wrapper aborted its own
    launch. The times are the wrapper's ISO strings. `wrapper_outcome`, `cause` and `error` are
    the record's own fields, which the adapter's oracle mapping reads. `launched` is False only
    when the wrapper never launched the command; `observed` is the command's end, seen at either
    look around the lifeline read that found the lifeline lost, or caused by the wrapper's own
    kill (docs/wrapper-protocol.md ss3, DL-544). `dropped` names the time fields of the
    wrapper's records that failed their check and were dropped, None when none was: with
    `ended_at` among them the outcome's end is the journal's time (DL-582)."""

    exit_code: int | None = None
    signal: int | None = None
    terminated_by: Literal["lifeline", "stop", "wrapper"] | None = None
    started_at: str | None = None
    ended_at: str | None = None
    wrapper_outcome: str | None = None
    cause: str | None = None
    launched: bool = True
    observed: Mapping[str, Any] | None = None
    error: str | None = None
    dropped: tuple[str, ...] | None = None


@dataclass(frozen=True)
class AttemptOutcome:
    """How an attempt ended: the data of ENDED, not a state. `record` is the evidence of an
    outcome that came from a wrapper record; `error` is the text of a failed spawn; `note` says
    why a restart could not read the attempt (a quarantine's reason, spec-restart §7)."""

    kind: Literal["natural", "stopped", "unobservable", "spawn_failed"]
    cause: str | None = None
    record: ExitRecord | None = None
    error: str | None = None
    note: str | None = None


@dataclass
class AttemptRecord:
    """The data of an attempt instance: the cause of the stop it took and how it ended."""

    cause: str | None = None
    outcome: AttemptOutcome | None = None


# -- the engine's actions


def _begin_drain(ctx: Context) -> Effects:
    """Set the deadline to now plus the longest stop sequence, `grace_term_s` for a closed pipe
    or `kill_s` for a KILLJOB already under way, which the close does not shorten, plus
    `grace_kill_s` and five seconds (DL-576). Journal the draining record, send `stop` to every
    unsettled attempt, cancel the file watchers and arm the deadline."""
    life: Lifecycle = ctx.data
    request: DrainRequest = ctx.event.payload
    sequence = max(request.grace_term_s, request.kill_s)
    life.deadline = request.now + sequence + request.grace_kill_s + DRAIN_MARGIN_S
    return Effects(
        intents=(
            Intent(JOURNAL_DRAINING),
            Intent(STOP_ATTEMPTS, ENGINE_STOP),
            Intent(CANCEL_WATCHERS),
            Intent(ARM_ABORT_DEADLINE, life.deadline),
        )
    )


def _deadline_now(ctx: Context) -> Effects:
    """A second stop request: the deadline is now. The attempts were already told to stop."""
    life: Lifecycle = ctx.data
    request: DrainRequest = ctx.event.payload
    life.deadline = request.now
    return Effects(intents=(Intent(ARM_ABORT_DEADLINE, life.deadline),))


def _shutdown_during_startup(ctx: Context) -> Effects:
    """A stop request during the replay: no attempt is live, so there is nothing to drain.
    Journal `shutdown_during_startup` and exit 0."""
    return Effects(intents=(Intent(JOURNAL_SHUTDOWN_DURING_STARTUP), Intent(EXIT_PROCESS, 0)))


def _clean_shutdown(ctx: Context) -> Effects:
    """Every attempt settled: record `clean_shutdown` and exit 0."""
    return Effects(intents=(Intent(RECORD_CLEAN_SHUTDOWN), Intent(EXIT_PROCESS, 0)))


def _unclean_shutdown(ctx: Context) -> Effects:
    """The deadline passed: record `unclean_shutdown` with the unsettled attempts and exit 0."""
    unsettled: tuple[str, ...] = tuple(ctx.event.payload)
    return Effects(intents=(Intent(RECORD_UNCLEAN_SHUTDOWN, unsettled), Intent(EXIT_PROCESS, 0)))


#: The engine process. Both rows into STOPPED exit 0; the shutdown record tells them apart.
ENGINE_LIFECYCLE: Final = Statechart(
    name="engine_lifecycle",
    root=State(
        "engine",
        regions=(
            Region(
                "phase",
                "STARTING",
                (
                    State("STARTING"),
                    State("RUNNING"),
                    State("DRAINING"),
                    State("STOPPED", final=True),
                ),
            ),
        ),
    ),
    rows=(
        Row(
            "engine_lifecycle.01",
            "STARTING",
            REPLAY_DONE,
            "RUNNING",
            note="The WAL replay is done and the engine serves.",
        ),
        Row(
            "engine_lifecycle.02",
            "RUNNING",
            STOP_REQUESTED,
            "DRAINING",
            action="begin_drain",
        ),
        Row(
            "engine_lifecycle.03",
            "DRAINING",
            STOP_REQUESTED,
            kind="internal",
            action="deadline_now",
        ),
        Row(
            "engine_lifecycle.04",
            "DRAINING",
            ALL_ATTEMPTS_SETTLED,
            "STOPPED",
            action="clean_shutdown",
        ),
        Row(
            "engine_lifecycle.05",
            "DRAINING",
            ABORT_DEADLINE,
            "STOPPED",
            action="unclean_shutdown",
        ),
        Row(
            "engine_lifecycle.06",
            "STARTING",
            STOP_REQUESTED,
            "STOPPED",
            action="shutdown_during_startup",
        ),
    ),
    actions={
        "begin_drain": _begin_drain,
        "shutdown_during_startup": _shutdown_during_startup,
        "deadline_now": _deadline_now,
        "clean_shutdown": _clean_shutdown,
        "unclean_shutdown": _unclean_shutdown,
    },
    time_events=(TimeEvent(ABORT_DEADLINE),),
    clock="logical",
    exclusions=(
        Exclusion(
            "STARTING",
            ALL_ATTEMPTS_SETTLED,
            "the tier posts it only while it drains",
        ),
        Exclusion(
            "STARTING",
            ABORT_DEADLINE,
            "the deadline is armed on entry to the drain only",
        ),
        Exclusion(
            "RUNNING",
            REPLAY_DONE,
            "the tier posts replay_done once, from STARTING",
        ),
        Exclusion(
            "RUNNING",
            ALL_ATTEMPTS_SETTLED,
            "the tier posts it only while it drains",
        ),
        Exclusion(
            "RUNNING",
            ABORT_DEADLINE,
            "the deadline is armed on entry to the drain only",
        ),
        Exclusion(
            "DRAINING",
            REPLAY_DONE,
            "the tier posts replay_done once, from STARTING",
        ),
    ),
)


# -- the attempt's actions


def _stop(ctx: Context) -> Effects:
    """Take the stop and keep its cause. One `stop_attempt` intent asks the wrapper to stop the
    command, or kills a wrapper that has not got its spec line (DL-576)."""
    record: AttemptRecord = ctx.data
    cause: str = ctx.event.payload
    record.cause = cause
    return Effects(intents=(Intent(STOP_ATTEMPT, cause),))


def _end(record: AttemptRecord, outcome: AttemptOutcome) -> Effects:
    """Keep the outcome and journal it."""
    record.outcome = outcome
    return Effects(intents=(Intent(RECORD_OUTCOME, outcome),))


def outcome_of(exit_record: ExitRecord, cause: str | None) -> AttemptOutcome:
    """The one place an outcome is derived from a wrapper record. `terminated_by` None is
    `natural`. `lifeline` is `stopped{lifeline}`. `stop` is `stopped` with the first cause of
    the stop the attempt holds, whatever cause the record carries (DL-576). When it holds none
    (a restart's), a record of a `kill` line is the oracle's kill, the one stop that writes
    one, and any other is `stop`. `wrapper` is `spawn_failed`. Every outcome carries the record
    as evidence."""
    match exit_record.terminated_by:
        case None:
            return AttemptOutcome("natural", record=exit_record)
        case "lifeline":
            return AttemptOutcome("stopped", cause="lifeline", record=exit_record)
        case "stop":
            if cause is None:
                cause = ORACLE_KILL if exit_record.cause == KILL_REQUESTED else "stop"
            return AttemptOutcome("stopped", cause=cause, record=exit_record)
        case "wrapper":
            return AttemptOutcome("spawn_failed", record=exit_record)


def _end_spawn_failed(ctx: Context) -> Effects:
    """The attempt never ran: outcome `spawn_failed`, with the error text."""
    error: str | None = ctx.event.payload
    return _end(ctx.data, AttemptOutcome("spawn_failed", error=error))


def _end_from_record(ctx: Context) -> Effects:
    """The wrapper recorded the command's end: the outcome is derived from the record
    (`outcome_of`). A command that exited before the TERM is `natural`; a record that names a
    stop or the lifeline is `stopped`; a wrapper that aborted its own launch is `spawn_failed`."""
    record: AttemptRecord = ctx.data
    return _end(record, outcome_of(ctx.event.payload, record.cause))


def _end_unobservable(ctx: Context) -> Effects:
    """No record: the wrapper exited without one. Outcome `unobservable`, with the cause of the
    stop the attempt took first, else the event's (`WRAPPER_LOST`, DL-576)."""
    record: AttemptRecord = ctx.data
    given: str | None = ctx.event.payload
    return _end(record, AttemptOutcome("unobservable", cause=record.cause or given))


def _end_engine_died(ctx: Context) -> Effects:
    """The engine that ran the attempt died and no record came: outcome `unobservable`, with the
    cause of the stop the attempt took first, else `engine_death`; or the outcome the restart
    gives (a quarantine) (spec-restart §4, DL-433)."""
    record: AttemptRecord = ctx.data
    given: AttemptOutcome | None = ctx.event.payload
    death = AttemptOutcome("unobservable", cause=record.cause or ENGINE_DEATH)
    return _end(record, given if given is not None else death)


#: One dispatched run. ENDED carries the outcome as data.
ATTEMPT: Final = Statechart(
    name="attempt",
    root=State(
        "attempt",
        regions=(
            Region(
                "phase",
                "SPAWNING",
                (
                    State("SPAWNING"),
                    State("RUNNING"),
                    State("STOPPING"),
                    State("ENDED", final=True),
                ),
            ),
        ),
    ),
    rows=(
        Row(
            "attempt.01",
            "SPAWNING",
            SPAWN_RECORDED,
            "RUNNING",
            note="`spawn.json` was seen.",
        ),
        Row("attempt.02", "SPAWNING", SPAWN_FAILED, "ENDED", action="end_spawn_failed"),
        Row("attempt.03", "SPAWNING", STOP, "STOPPING", action="stop"),
        Row("attempt.04", "RUNNING", STOP, "STOPPING", action="stop"),
        Row("attempt.05", "RUNNING", EXIT_RECORDED, "ENDED", action="end_from_record"),
        Row("attempt.06", "STOPPING", EXIT_RECORDED, "ENDED", action="end_from_record"),
        Row(
            "attempt.08",
            "STOPPING",
            STOP,
            kind="ignored",
            note="The wrapper already stops the command; the first cause stands.",
        ),
        Row(
            "attempt.09",
            "STOPPING",
            SPAWN_RECORDED,
            kind="ignored",
            note="The command started before the stop reached the wrapper, which stops it; the"
            " tier keeps the pid and starts nothing (DL-576).",
        ),
        Row("attempt.10", "STOPPING", SPAWN_FAILED, "ENDED", action="end_spawn_failed"),
        Row("attempt.11", "SPAWNING", EXIT_RECORDED, "ENDED", action="end_from_record"),
        Row("attempt.12", "SPAWNING", WRAPPER_GONE, "ENDED", action="end_unobservable"),
        Row("attempt.13", "RUNNING", WRAPPER_GONE, "ENDED", action="end_unobservable"),
        Row("attempt.14", "STOPPING", WRAPPER_GONE, "ENDED", action="end_unobservable"),
        Row("attempt.15", "SPAWNING", ENGINE_DIED, "ENDED", action="end_engine_died"),
        Row("attempt.16", "RUNNING", ENGINE_DIED, "ENDED", action="end_engine_died"),
        Row("attempt.17", "STOPPING", ENGINE_DIED, "ENDED", action="end_engine_died"),
    ),
    actions={
        "stop": _stop,
        "end_spawn_failed": _end_spawn_failed,
        "end_from_record": _end_from_record,
        "end_unobservable": _end_unobservable,
        "end_engine_died": _end_engine_died,
    },
    clock="logical",
    exclusions=(
        Exclusion(
            "RUNNING",
            SPAWN_RECORDED,
            "the tier posts spawn_recorded once, from SPAWNING, and a poll that finds"
            " spawn.json and status.json together posts spawn_recorded first",
        ),
        Exclusion(
            "RUNNING",
            SPAWN_FAILED,
            "a spawn that left spawn.json did not fail",
        ),
    ),
)
