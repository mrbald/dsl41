"""The 2.x attempt and engine lifecycle tiers (DL-424, DL-426).

An attempt is one launch of a run. Its durable identity is the `run_id` its `dispatch` record
binds, a uuid4 (DL-118); its ordinal `n` counts the attempts of one run from 1 and names its
spool directory and its display (`attempt_id`). The attempt tier keeps one
`engine_charts.ATTEMPT` instance per run id on the executor it is given, posts the events the
adapter's observations imply, and carries out the chart's intents through an injected
`Processes`. The engine tier keeps the one `engine_charts.ENGINE_LIFECYCLE` instance and carries
out its intents through an injected `EngineEffects`. Neither tier reads a clock or touches a
process itself; the engine (`runner.Engine`) is both injections.

An attempt ends when its wrapper has exited and its record, or the absence of one, was read: a
stop asks the wrapper and waits for nothing else, and nothing is looked for after the end
(DL-576).

The pure parts are here too: the translation of the wrapper's `status.json` into an
`ExitRecord` (`exit_record_from_status`), what each outcome feeds the oracle
(`oracle_input_for`), and the interruption rule's plan for each outcome (`follow_up_plan`). The
spool files are the frozen `docs/wrapper-protocol.md` shapes.

A tier posts each event and handles the outcomes after the macrostep, so an intent that posts
again (the drain's stop of every attempt) never re-enters the executor.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, Protocol

from dsl41.engine_charts import (
    ABORT_DEADLINE,
    ALL_ATTEMPTS_SETTLED,
    ARM_ABORT_DEADLINE,
    ATTEMPT,
    CANCEL_WATCHERS,
    ENGINE_DIED,
    ENGINE_KEY,
    ENGINE_LIFECYCLE,
    EXIT_PROCESS,
    KILL_REQUESTED,
    EXIT_RECORDED,
    JOURNAL_DRAINING,
    JOURNAL_SHUTDOWN_DURING_STARTUP,
    RECORD_CLEAN_SHUTDOWN,
    RECORD_OUTCOME,
    RECORD_UNCLEAN_SHUTDOWN,
    REPLAY_DONE,
    SPAWN_FAILED,
    SPAWN_RECORDED,
    STOP,
    STOP_ATTEMPT,
    STOP_ATTEMPTS,
    STOP_REQUESTED,
    WRAPPER_GONE,
    WRAPPER_LOST,
    AttemptOutcome,
    AttemptRecord,
    DrainRequest,
    ExitRecord,
    Intent,
    Lifecycle,
)
from dsl41.engine_charts import ORACLE_KILL as _ORACLE_KILL
from dsl41 import runner_wrapper as _wrapper
from dsl41.runner_adapters import AdapterResult, Failed, outcome_from_status
from dsl41.ir import Semantics
from dsl41.state_machine import Event, Executor, Outcome

#: The `status.json` cause the wrapper writes when the lifeline was lost, with the command's end
#: inside `observed` (DL-503). The wrapper's own definition (DL-582).
LIFELINE_CAUSE: Final = _wrapper.LIFELINE_CAUSE

#: The oracle statuses that count as a live run for the interruption rule: a box member can be
#: dispatched while its row is still STARTING.
LIVE_STATUSES: Final = frozenset({"STARTING", "RUNNING"})
#: The interruption allowance before a CMD job's configured retries (DL-424, DL-485).
MAX_ATTEMPTS_PER_RUN: Final = 5
#: The cause of a stop the oracle decided (`engine_charts.ORACLE_KILL`): a KILLJOB, a
#: `term_run_time`, a run the oracle ended. Its outcome gets plan `none`: the oracle has ended
#: the run (DL-424).
ORACLE_KILL: Final = _ORACLE_KILL
#: The attempt states that are not settled.
UNSETTLED: Final = frozenset({"SPAWNING", "RUNNING", "STOPPING"})
_ATTEMPT_STATES: Final = frozenset({*UNSETTLED, "ENDED"})
_ENGINE_STATES: Final = frozenset({"STARTING", "RUNNING", "DRAINING", "STOPPED"})


# -- the attempt's name and spool


def attempt_id(job: str, run_number: int, n: int) -> str:
    """An attempt's display name `<job>.<run>.<n>`; `n` counts from 1 within one run. The
    attempt's identity is its run id, never this name (DL-118)."""
    return f"{job}.{run_number}.{n}"


# -- the exit record


def exit_record_from_status(
    status: Mapping[str, Any],
    *,
    stop_in_progress: bool,
    spawn: Mapping[str, Any] | None = None,
    dropped: tuple[str, ...] = (),
) -> ExitRecord:
    """Translate one `status.json` into one `ExitRecord`.

    | status.json | terminated_by | outcome |
    | exited or signaled, no stop in progress | None | natural |
    | any record of a command while this attempt's stop is in progress | stop | stopped{cause} |
    | terminated, cause "kill requested" | stop | stopped |
    | terminated, cause "parent lost", no stop in progress | lifeline | stopped{lifeline} |
    | terminated, `observed` present and null | launched false | as its cause says |
    | spawn_failed | wrapper, launched false | spawn_failed |
    | terminated, cause "spawn record write failed ..." | wrapper, launched true | spawn_failed |

    A record that lands while this attempt's stop is in progress, which the caller says with
    `stop_in_progress`, is the stop's whatever its cause: the outcome takes the first cause the
    engine recorded, and the command's own end is in `observed` (DL-576). A command that exited
    before the stop was recorded before it. A `kill` line is written only for a stop, so its
    record is a stop's at a restart too. Any other record is natural and keeps the wrapper's
    outcome, so `oracle_input_for` maps it as `outcome_from_status` does. `spawn` is the
    attempt's `spawn.json`, which gives the start time; `status.json` has none. A `terminated`
    record with a null `observed` is the stop of a wrapper that started no command: the stop
    arrived while it opened the job's files (DL-575). The records are the spool decoder's
    readable ones (`runner_adapters.decode_spool_record`): `dropped` names the time fields it
    dropped from them, which the record keeps as its label (DL-582).
    """
    outcome = status.get("outcome")
    cause = status.get("cause")
    terminated_by: Literal["lifeline", "stop", "wrapper"] | None = None
    launched = True
    if outcome == "terminated" and _wrapper.is_spawn_record_cause(cause):
        terminated_by = "wrapper"
    elif outcome in ("exited", "signaled", "terminated") and stop_in_progress:
        terminated_by = "stop"
    elif outcome == "terminated" and cause == KILL_REQUESTED:
        terminated_by = "stop"
    elif outcome == "terminated" and cause == LIFELINE_CAUSE:
        terminated_by = "lifeline"
    elif outcome == "spawn_failed":
        terminated_by, launched = "wrapper", False
    if outcome == "terminated" and "observed" in status and status["observed"] is None:
        launched = False
    exit_code, sig, observed, error = (
        status.get(name) for name in ("exit_code", "signal", "observed", "error")
    )
    started = spawn.get("started_at") if spawn is not None else None
    ended = status.get("ended_at")
    return ExitRecord(
        exit_code=exit_code if isinstance(exit_code, int) else None,
        signal=sig if isinstance(sig, int) else None,
        terminated_by=terminated_by,
        started_at=started if isinstance(started, str) else None,
        ended_at=ended if isinstance(ended, str) else None,
        wrapper_outcome=outcome if isinstance(outcome, str) else repr(outcome),
        cause=None if cause is None else str(cause),
        launched=launched,
        observed=dict(observed) if isinstance(observed, Mapping) else None,
        error=None if error is None else str(error),
        dropped=dropped or None,
    )


def _status_of(record: ExitRecord) -> dict[str, Any]:
    """The `status.json` fields `outcome_from_status` reads, back from the record."""
    fields = {
        "outcome": record.wrapper_outcome,
        "exit_code": record.exit_code,
        "signal": record.signal,
        "cause": record.cause,
        "error": record.error,
    }
    return {name: value for name, value in fields.items() if value is not None}


# -- what the oracle is told


def oracle_input_for(outcome: AttemptOutcome) -> AdapterResult | None:
    """What an outcome feeds the oracle, through the adapter's own table.

    A completing natural outcome feeds what `outcome_from_status` maps the wrapper's record
    to: the raw exit code, which the oracle classifies (DL-41), or TERMINATED for a signal death.
    spawn_failed feeds
    FAILURE with cause `wrapper_spawn_failed`; the outcome keeps the error as evidence. stopped
    and unobservable feed nothing: the interruption rule decides (DL-424). A retried natural
    exit feeds nothing (DL-485).
    """
    if outcome.kind == "natural":
        if outcome.record is None:
            raise AssertionError("a natural outcome always carries its record")
        return outcome_from_status(_status_of(outcome.record))
    if outcome.kind == "spawn_failed":
        # a literal cause, so the simulation register derives it (DL-209)
        return Failed("wrapper_spawn_failed")
    return None


# -- the interruption rule

#: What a held interrupted attempt feeds the oracle, with `hold: true` beside it: a FAILURE with
#: cause `interrupted` that holds the job in the same transition (DL-424). A literal cause, so
#: the simulation register derives it (DL-209).
HOLD_INPUT: Final = Failed("interrupted")

FEED_STATUS: Final = "feed_status"
SET_ON_HOLD: Final = "set_on_hold"
DISPATCH: Final = "dispatch"


@dataclass(frozen=True)
class Interrupted:
    """The evidence a held interrupted attempt leaves on its row: the outcome's kind and cause,
    the wrapper's record where there is one (its signal or exit code, top level or as the
    wrapper observed it after its own kill), and the attempt limit when that is why it is
    held."""

    attempt: str
    kind: str
    cause: str | None
    started_at: str | None
    ended_at: str | None
    signal: int | None
    exit_code: int | None
    limit: int | None = None
    #: the attempt's run id; `attempt` is its display name
    run_id: str | None = None
    #: why a restart could not read the attempt, with the pids known (a quarantine, spec-restart
    #: §7); None otherwise, and then left out of the record
    note: str | None = None


@dataclass(frozen=True)
class Replacement:
    """The attempt a `rerun` plan dispatches: its run id, minted when the plan is chosen so the
    plan names it before it can run, and its ordinal."""

    run_id: str
    ordinal: int


@dataclass(frozen=True)
class FollowUpStep:
    """One effect of a plan. `detail` is what it needs: the oracle input of `feed_status`, the
    evidence of `set_on_hold`, the `Replacement` of `dispatch`. `done_seq` is the
    journal sequence of the transaction that performed it, None until then."""

    effect: str
    detail: Any = None
    done_seq: int | None = None

    def done(self, seq: int) -> FollowUpStep:
        return replace(self, done_seq=seq)


@dataclass(frozen=True)
class FollowUp:
    """The plan committed with an outcome: `complete`, `none`, `hold` or `rerun`, and its steps in
    the order they run."""

    kind: Literal["complete", "none", "hold", "rerun"]
    steps: tuple[FollowUpStep, ...] = ()


def follow_up_plan(
    outcome: AttemptOutcome,
    *,
    job: str,
    run_number: int,
    attempt: int,
    in_catalog: bool,
    live_run: tuple[int, str] | None,
    marked: bool,
    run_id: str | None = None,
    mint: Callable[[], str] = lambda: str(uuid.uuid4()),
    quarantined: str | None = None,
    cmd_semantics: Semantics | None = None,
    schedule_halted: bool = False,
) -> FollowUp:
    """The interruption rule (DL-424), as a plan for the outcome of attempt `attempt` of run
    `run_number` of `job`.

    The caller's precondition: `in_catalog` and `marked` are read from the applied catalog and
    its `non-idempotent.toml`. An update in STOPPING is applied before any plan is chosen.
    `live_run` is the oracle's current (run number, status) for the job, or None.

    A catalog CMD's failing natural exit reruns while its current run is live and its ordinal
    is at most `n_retrys`; nothing is fed to the oracle (DL-485). `cmd_semantics` is that CMD's
    applied semantics, None for other job types. Other natural outcomes and spawn failures
    complete. Only `oracle_input_for` interprets a natural outcome's record.
    stopped or unobservable: `none` when the job left the catalog, when the stop was the
    oracle's own kill (`oracle_kill`), or when the oracle's current run is not this run in
    STARTING or RUNNING, because the oracle's own end stands. Else `hold` for a marked job, and
    for attempt `MAX_ATTEMPTS_PER_RUN + n_retrys` or above: one step, a FAILURE with cause
    `interrupted` that holds the job in the same transition, with the evidence, which names
    the limit in the second case. Else `rerun`: one dispatch of the next attempt of the same
    run, under a run id `mint` gives. `run_id` is the interrupted attempt's own, which the
    evidence carries.

    `quarantined` is the reason a restart could not read the attempt: it forces `hold` wherever
    the job would rerun, whatever its marking, and the evidence carries the reason (spec-restart
    §7, DL-433). The oracle's own end still stands.

    A schedule halt replaces a newly chosen rerun with a completion. A stopped attempt
    feeds its observed result, or interruption failure if its result could not be read.
    """
    n_retrys = 0 if cmd_semantics is None else cmd_semantics.n_retrys
    live = live_run is not None and live_run[0] == run_number and live_run[1] in LIVE_STATUSES
    if outcome.kind in ("natural", "spawn_failed"):
        result = oracle_input_for(outcome)
        if (
            outcome.kind == "natural"
            and in_catalog
            and live
            and cmd_semantics is not None
            and not schedule_halted
            and attempt <= n_retrys
            and type(result) is int
            and not cmd_semantics.exit_is_success(result)
        ):
            return FollowUp("rerun", (FollowUpStep(DISPATCH, Replacement(mint(), attempt + 1)),))
        return FollowUp("complete", (FollowUpStep(FEED_STATUS, result),))
    if not in_catalog or outcome.cause == ORACLE_KILL:
        # the oracle ended the run itself; nothing follows, whatever its row says now
        return FollowUp("none")
    if not live:
        return FollowUp("none")
    this = attempt_id(job, run_number, attempt)
    limit = MAX_ATTEMPTS_PER_RUN + n_retrys
    limited = attempt >= limit
    # PENDING: E7 -- an unobservable attempt takes this rule; the FAILURE it feeds is a marked
    # job's `interrupted`, never `exit_status_unobservable` (DL-424 narrows E7)
    if marked or limited or quarantined is not None:
        record = outcome.record or ExitRecord()
        observed = record.observed or {}
        sig, code = (
            value if value is not None else _wire_int(observed.get(name))
            for value, name in ((record.signal, "signal"), (record.exit_code, "exit_code"))
        )
        evidence = Interrupted(
            this,
            outcome.kind,
            outcome.cause,
            record.started_at,
            record.ended_at,
            sig,
            code,
            limit if limited else None,
            run_id,
            quarantined,
        )
        # one oracle transition: the FAILURE holds the job before its own start or a dependent's
        # is evaluated, so a marked job never runs again on its own failure (DL-424)
        return FollowUp("hold", (FollowUpStep(SET_ON_HOLD, evidence),))
    if schedule_halted:
        observed_record = outcome.record
        result = (
            outcome_from_status(_status_of(observed_record))
            if observed_record is not None
            and observed_record.launched
            and observed_record.wrapper_outcome in ("exited", "signaled", "terminated")
            else Failed("interrupted")
        )
        return FollowUp("complete", (FollowUpStep(FEED_STATUS, result),))
    return FollowUp("rerun", (FollowUpStep(DISPATCH, Replacement(mint(), attempt + 1)),))


def _wire_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# -- the attempt tier


class Processes(Protocol):
    """What the attempt tier asks of the world. Each call returns at once."""

    def stop(self, attempt: str, cause: str) -> None:
        """Ask the attempt's wrapper to stop its command: a `kill` line for a KILLJOB, the
        pipe's close for every other stop, a kill of a wrapper that has not got its spec line
        (DL-575, DL-576). An attempt with no wrapper of this engine (a restart's) gets nothing."""

    def end_lost(self, attempt: str) -> None:
        """The attempt's wrapper exited with no record: one the engine did not kill is lost, and
        what carries the attempt's marker is KILLed before the end is posted (DL-576)."""

    def record_outcome(self, attempt: str, outcome: AttemptOutcome) -> None:
        """Journal the outcome and the interruption rule's plan in one transaction. The attempt
        stays unsettled until `AttemptTier.plan_done`."""


@dataclass
class _Attempt:
    """The tier's own facts about one attempt: its spawn record, the time field the decoder
    dropped from it, and whether its plan is done."""

    spawn: Mapping[str, Any] | None = None
    dropped: tuple[str, ...] = ()
    plan_done: bool = False


class AttemptTier:
    """One `ATTEMPT` instance per attempt, on `machines`, keyed by this tier and the attempt's
    run id.

    The methods are the adapter's observations. A stop returns at once: the wrapper stops the
    command, and its exit ends the attempt (DL-576). `on_settled` is called after an attempt
    ends and its intents are done.
    """

    def __init__(self, processes: Processes, *, machines: Executor | None = None) -> None:
        self.processes = processes
        self.machines = machines if machines is not None else Executor()
        self.on_settled: Callable[[], None] | None = None
        #: records that came after their attempt ended: evidence, never an outcome (DL-424)
        self.late_records: dict[str, list[ExitRecord]] = {}
        self._attempts: dict[str, _Attempt] = {}

    def key(self, attempt: str) -> tuple[AttemptTier, str]:
        """The executor's key of an attempt: this tier and the id."""
        return (self, attempt)

    def __repr__(self) -> str:
        return f"attempts@{id(self):x}"

    # -- reads

    def state(self, attempt: str) -> str:
        """SPAWNING, RUNNING, STOPPING or ENDED."""
        (leaf,) = self.machines.active(self.key(attempt)) & _ATTEMPT_STATES
        return leaf

    def outcome(self, attempt: str) -> AttemptOutcome | None:
        record: AttemptRecord = self.machines.data(self.key(attempt))
        return record.outcome

    def unsettled(self) -> tuple[str, ...]:
        """The attempts not yet ENDED, and the ENDED ones whose plan is not done, in dispatch
        order."""
        return tuple(a for a in self._attempts if self.is_unsettled(a))

    def is_unsettled(self, attempt: str) -> bool:
        """Whether an attempt this tier instantiated is not ENDED, or its plan is not done."""
        return self.state(attempt) in UNSETTLED or not self._known(attempt).plan_done

    def spawn(self, attempt: str) -> Mapping[str, Any] | None:
        """The attempt's `spawn.json` as the tier took it, or None."""
        return self._known(attempt).spawn

    def knows(self, attempt: str) -> bool:
        """Whether `attempt` was dispatched here and not forgotten."""
        return attempt in self._attempts

    def plan_done(self, attempt: str) -> None:
        """The wiring says the attempt's follow-up plan is done, which settles an ENDED attempt.
        It calls this at once for a `none` plan and for a `rerun` plan whose dispatch waits for
        the restart. A `complete` or `hold` plan, and a `rerun` dispatched now, is done only
        after its last step."""
        self._known(attempt).plan_done = True
        if self.on_settled is not None:
            self.on_settled()

    # -- the observations

    def dispatch(self, attempt: str) -> str:
        """Start the instance of the attempt with run id `attempt` before anything spawns;
        answers the id."""
        self.machines.start(self.key(attempt), ATTEMPT, AttemptRecord())
        self._attempts[attempt] = _Attempt()
        self.machines.run()
        return attempt

    def engine_died(self, attempt: str, outcome: AttemptOutcome | None = None) -> None:
        """A restart found no record: the attempt ended with the engine that ran it, as
        `unobservable` with its first stop's cause or `engine_death`, or with `outcome` (a
        quarantine) (spec-restart §4, DL-433)."""
        self._post(attempt, Event(ENGINE_DIED, outcome))

    def spawn_recorded(
        self, attempt: str, spawn: Mapping[str, Any], *, dropped: tuple[str, ...] = ()
    ) -> None:
        """`spawn.json` appeared, readable, `dropped` naming a time field the decoder dropped.
        Post it before any record found in the same poll; a second sight of it posts nothing,
        because the chart takes it once. In STOPPING the chart keeps the pid and starts nothing
        (DL-576)."""
        known = self._known(attempt)
        if known.spawn is not None:
            return
        known.spawn, known.dropped = spawn, dropped
        self._post(attempt, Event(SPAWN_RECORDED, spawn))

    def status_recorded(
        self, attempt: str, status: Mapping[str, Any], *, dropped: tuple[str, ...] = ()
    ) -> AttemptOutcome | None:
        """`status.json` appeared, readable, `dropped` naming a time field the decoder dropped:
        translate it and post `exit_recorded`. Any record is the stop's while the attempt is
        STOPPING. A record for an ended attempt is kept in `late_records` and changes nothing.
        Answers the outcome the record gave, read before its intents run (they can forget the
        attempt), or None for a late record."""
        known = self._known(attempt)
        stopping = self.state(attempt) == "STOPPING"
        record = exit_record_from_status(
            status,
            stop_in_progress=stopping,
            spawn=known.spawn,
            dropped=known.dropped + dropped,
        )
        if self.state(attempt) == "ENDED":
            self.late_records.setdefault(attempt, []).append(record)
            self._post(attempt, Event(EXIT_RECORDED, record))
            return None
        outcomes = self.machines.dispatch(self.key(attempt), Event(EXIT_RECORDED, record))
        ended = self.outcome(attempt)
        self._perform(attempt, outcomes)
        return ended

    def spawn_failed(self, attempt: str, error: str | None) -> None:
        """The adapter could not start the wrapper or hand it the spec: nothing launched. Once
        `spawn.json` was seen the spawn did not fail, so the call posts nothing."""
        if self._known(attempt).spawn is not None:
            return
        self._post(attempt, Event(SPAWN_FAILED, error))

    def wrapper_exited(self, attempt: str, spawn: Mapping[str, Any] | None) -> None:
        """The wrapper exited and left no `status.json`. `spawn` is the `spawn.json` read now; one
        not yet posted is posted first. A lost wrapper's command is ended by its marker
        (`Processes.end_lost`); then the attempt ends `unobservable`, with its stop's cause or
        `wrapper_lost` (DL-576)."""
        known = self._known(attempt)
        if spawn is not None and known.spawn is None:
            self.spawn_recorded(attempt, spawn)
        self.processes.end_lost(attempt)
        self._post(attempt, Event(WRAPPER_GONE, WRAPPER_LOST))

    def stop(self, attempt: str, cause: str) -> None:
        """Stop one attempt: `oracle_kill`, `update_stop` or `engine_stop`. An attempt already
        STOPPING keeps its first cause."""
        self._known(attempt)
        self._post(attempt, Event(STOP, cause))

    def stop_all(self, cause: str) -> None:
        """Stop every attempt not yet ENDED."""
        for attempt in [a for a in self._attempts if self.state(a) in UNSETTLED]:
            self.stop(attempt, cause)

    def forget(self, attempt: str) -> None:
        """Drop an ended attempt whose wrapper has exited, so no later observation can come. An
        attempt whose plan is not done is refused: it is still unsettled."""
        if not self._known(attempt).plan_done:
            raise ValueError(f"attempt {attempt!r}: its plan is not done")
        self.machines.forget(self.key(attempt))
        del self._attempts[attempt]

    # -- inside

    def _known(self, attempt: str) -> _Attempt:
        try:
            return self._attempts[attempt]
        except KeyError:
            raise KeyError(f"no attempt {attempt!r} was dispatched") from None

    def _post(self, attempt: str, event: Event) -> None:
        """Post one event, then carry out the intents of its macrostep in order."""
        outcomes = self.machines.dispatch(self.key(attempt), event)
        self._perform(attempt, outcomes)

    def _perform(self, attempt: str, outcomes: list[Outcome]) -> None:
        for intent in (i for outcome in outcomes for i in outcome.intents):
            name = intent.name
            if name == STOP_ATTEMPT:
                self.processes.stop(attempt, intent.detail)
            elif name == RECORD_OUTCOME:
                self.processes.record_outcome(attempt, intent.detail)
            else:
                # ATTEMPT emits a closed intent set, declared in engine_charts (DL-426).
                raise AssertionError(f"attempt {attempt!r}: no effect for the intent {name!r}")


# -- the engine lifecycle tier


class EngineEffects(Protocol):
    """What the engine tier asks of the world. Every call returns at once."""

    def journal_draining(self) -> None: ...

    def cancel_watchers(self) -> None: ...

    def arm_abort_deadline(self, deadline: float) -> None:
        """Call `EngineTier.abort_deadline()` at `deadline`; replaces an earlier one."""

    def record_clean_shutdown(self) -> None: ...

    def record_unclean_shutdown(self, unsettled: tuple[str, ...]) -> None: ...

    def journal_shutdown_during_startup(self) -> None: ...

    def exit_process(self, code: int) -> None: ...


class EngineTier:
    """The one `ENGINE_LIFECYCLE` instance, on the attempt tier's executor.

    `all_attempts_settled` is posted only in DRAINING: once the drain's intents are done with
    no attempt unsettled, and when the wiring reports `plan_done` for the last unsettled
    attempt. A plan is done when the wiring says so, not when it is committed; in DRAINING it
    says so at once for a `rerun` plan, whose dispatch waits for the restart.
    """

    def __init__(self, effects: EngineEffects, attempts: AttemptTier) -> None:
        self.effects = effects
        self.attempts = attempts
        self.machines = attempts.machines
        attempts.on_settled = self._settle_check
        self._busy = False
        self._replayed = False
        self.machines.start(ENGINE_KEY, ENGINE_LIFECYCLE, Lifecycle())
        self.machines.run()

    @property
    def state(self) -> str:
        """STARTING, RUNNING, DRAINING or STOPPED."""
        (leaf,) = self.machines.active(ENGINE_KEY) & _ENGINE_STATES
        return leaf

    @property
    def deadline(self) -> float | None:
        life: Lifecycle = self.machines.data(ENGINE_KEY)
        return life.deadline

    def replay_done(self) -> None:
        """The replay is done. A second call posts nothing, because the chart takes it once."""
        if self._replayed:
            return
        self._replayed = True
        self._post(Event(REPLAY_DONE))

    def stop_requested(self, request: DrainRequest) -> None:
        """SIGTERM or `engine stop`. A second one while draining moves the deadline to now."""
        self._post(Event(STOP_REQUESTED, request))

    def abort_deadline(self) -> None:
        self._post(Event(ABORT_DEADLINE, self.attempts.unsettled()))

    # -- inside

    def _post(self, event: Event) -> None:
        self._busy = True
        try:
            outcomes = self.machines.dispatch(ENGINE_KEY, event)
            for intent in (i for outcome in outcomes for i in outcome.intents):
                self._perform(intent)
        finally:
            self._busy = False
        self._settle_check()

    def _perform(self, intent: Intent) -> None:
        name, detail = intent.name, intent.detail
        if name == JOURNAL_DRAINING:
            self.effects.journal_draining()
        elif name == STOP_ATTEMPTS:
            self.attempts.stop_all(detail)
        elif name == CANCEL_WATCHERS:
            self.effects.cancel_watchers()
        elif name == ARM_ABORT_DEADLINE:
            self.effects.arm_abort_deadline(detail)
        elif name == RECORD_CLEAN_SHUTDOWN:
            self.effects.record_clean_shutdown()
        elif name == RECORD_UNCLEAN_SHUTDOWN:
            self.effects.record_unclean_shutdown(detail)
        elif name == JOURNAL_SHUTDOWN_DURING_STARTUP:
            self.effects.journal_shutdown_during_startup()
        elif name == EXIT_PROCESS:
            self.effects.exit_process(detail)
        else:
            # ENGINE_LIFECYCLE emits a closed intent set in engine_charts (DL-426).
            raise AssertionError(f"engine: no effect for the intent {name!r}")

    def _settle_check(self) -> None:
        """Post `all_attempts_settled` in DRAINING once no attempt is unsettled, its plan done
        included; the chart excludes it in STARTING and RUNNING. An attempt that ends while this tier carries out a
        drain's intents is checked when they are done."""
        if self._busy or self.state != "DRAINING" or self.attempts.unsettled():
            return
        self._post(Event(ALL_ATTEMPTS_SETTLED))
