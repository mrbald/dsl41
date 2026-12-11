"""Runner engine: the sans-IO shell over the oracle.

Normative spec: docs/runner-design.md (DL-41, DL-41a). The Oracle is the single semantics
authority; the engine contributes dispatch (adapters), time (the ss9 clock domains),
durability (WAL), the calendar scheduler and the control surface. The bisimulation gate
(ss13, ss14) runs every SEM trace test through both Oracle-direct and Engine(VirtualClock,
FakeAdapter) with identical traces.

The clocks (runner_clock), adapters (runner_adapters), WAL (runner_journal), calendar scheduler
(runner_scheduler; its timezone ladder lives in `timezones`, DL-163), preflight
(runner_preflight), the ss10 control plane (runner_control, DL-78) and possession of a run root
(genesis and resume: runner_startup, DL-106) each own their file and their part of this
contract (DL-74). This
module is the engine loop that runs while an estate is live, over an Engine that
runner_startup constructs and hands over.

Engine loop (ss4, single writer): exactly one task owns the Oracle, which is not reentrant.
Event sources are injected events, the control socket, the scheduler and adapter
completions. Each iteration processes the earliest work item at or before the horizon.
Determinism pins, each with a test:

- A queued event and an oracle timer due at the same instant: the event is fed and
  Oracle.feed() fires timers due <= ev.at first, so the timer precedes the event, as in
  oracle-direct scripts.
- An oracle timer due strictly before every queued event: the clock advances and
  Oracle.advance(now) fires it. Feed-only and advance+feed are equivalent (ss13). Timers due
  at or before the already-processed instant follow the frontier rule (run_until_quiescent
  docstring): they stay lazy until time moves past that instant, as oracle-direct feed()
  leaves them armed until the next event.
- An adapter sleep due: the same clock advance resolves it; the adapter task then enqueues
  its completion, which feeds like any other event. The event queue is ordered by
  (at, arrival seq), not FIFO: pre-injected script events carry future timestamps while
  completions enqueue at the processed frontier, so FIFO would feed a later-stamped external
  ahead of an earlier completion and break the oracle's non-decreasing feed discipline. At
  equal times arrival order decides.

Under VirtualClock the natural-exit vs kill race always resolves to the kill: a terminal
decision cancels the adapter task before its completion can enqueue (the settle step separates
resolution from enqueueing, and cancel lands between them). The stale-completion gate
therefore guards the REAL time domain, where a process exit can already be queued when the
oracle decides terminal; virtual runs exercise it only white-box (test_runner.py).

Dispatch table (ss4): an emitted STATUS STARTING for a job_type with a registered adapter
spawns an adapter task, but only for an ORACLE-DECIDED start: the event is the one the input's
numbered start entry wrote, the input did not end that run, and the run is past the last one
dispatched (the ghost-run gate; DL-537, DL-550, DL-551). An injected CHANGE_STATUS-parity
STARTING writes no numbered entry and, vendor parity, launches nothing. A decided start that
waits is discharged in the transaction of the input that ends its run (DL-551). An emitted
terminal status for a job with a live task cancels it (KILLJOB / term_run_time: the oracle
decides, the shell kills). A cancelled adapter never reports, and anything it dies with other
than the cancellation re-raises at the next settle. Boxes have no adapter row; ON_NOEXEC
bypass never emits STARTING, so nothing spawns. MUST_START/MUST_COMPLETE alarms are journal
and UI surface only.

Journal before effect (ss7, DL-44): an input's decision record is durable before anything it
implies is dispatched, and a start's `dispatch` record, naming the run's `run_id`, is durable
before its adapter task exists. A kill is not journaled: the oracle's terminal status is the
record, and a tethered wrapper records how its command died (ss6a).

Stale-completion gate (ss4, DL-41 decision 4): completions carry (job, run_number). The engine
drops any completion whose run_number mismatches the current one or whose row is not
STARTING or RUNNING (terminal, or INACTIVE or QUE_WAIT after an injected INACTIVE; DL-235),
and records it on Engine.drops and in the WAL. The gate guards ONLY engine-made completions:
externally injected STATUS keeps sendevent CHANGE_STATUS parity and may overwrite terminal
statuses (oracle module docstring). `Event.source` identifies the engine-made ones (DL-68), so
replay reaches the same verdict from the same field.

Admission (concurrency-model ss4, DL-89): every input goes through ONE admission order (S2):
operator commands, scheduler ticks, adapter completions, reconciliation injections and
standalone time observations. `_admit_and_apply` is that order, and its docstring maps it to
the frozen steps. The gate above runs AFTER the input is durably admitted, so a rejection is a
recorded decision and replay can honour it. The batch's time observation applies even when the
attempt is rejected (DL-44's advance record). The engine holds the log's position in
`frontiers` and its decisions in `decisions`, both restored from the log on resume.

Preconditions (concurrency-model ss0/ss6, DL-90) are MANDATORY (S3) for externally requested
mutations. `submit` is the external door: it takes a concurrency-model ss6 envelope carrying
the revision the caller read and returns the DECISION; the loop resolves its future at step 7,
because a precondition whose outcome the caller cannot see is not a precondition. `inject` is
the engine's own door: the scheduler, adapters, reconciliation and test scripts are inside the
trust boundary, and ss0's rule is about what crosses it. A refusal (steps 1-2) and a rejection
(step 6) are different facts: a refusal never entered the log and is recorded only on
`refused_inputs`; a rejection is a decision with an index.

Lifecycle (ss6-ss7; DL-41a and DL-42 pin the semantics):

- Kill-wins gate ordering (DL-44): before gating a completion, the engine fires the oracle
  timers due at or before the completion's timestamp (feed() fires exactly these anyway), so the
  gate sees every kill decision first and drops the late natural exit. A kill, once decided, is
  never overwritten by a completion the engine made. Externally injected STATUS keeps
  CHANGE_STATUS overwrite parity.
- Resume (ss7) lives in runner_startup (DL-106). Reconciliation completions arrive through
  `inject(source="reconcile")` and go through the ss4 stale gate like any adapter completion,
  so a late real record cannot overwrite a terminal state replay already reached.

Loop commit discipline (ss5, ss8; DL-45): in the real domain the loop commits to work
(journaling an advance, popping a scheduler tick, feeding an event) only once its instant is
due (<= now). Anything earlier is waited for INTERRUPTIBLY, so a control injection or adapter
completion arriving mid-wait re-plans the iteration; otherwise a completion stamped inside the
sleep would feed behind the already-advanced oracle clock. Virtual-domain jumps never yield
mid-move.

The ss10 control plane (socket server, wire vocabulary, clients) lives in runner_control.py
(DL-78) and is frozen in docs/control-protocol.md. Control mutations arrive through
Engine.submit. They are journaled by the queued-input path (`_Do.EVENT`), and the single-writer
loop serializes them, so that tier carries no controller lease (DL-41a). Query handlers read the
oracle store between feeds, which is safe because feed() never yields.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import time
import uuid

from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum, auto
from pathlib import Path
import os
from typing import Any, Final

from dsl41.engine_charts import QUARANTINED, UPDATE_STOP, AttemptOutcome, DrainRequest, Intent
from dsl41.ir import CatalogIR, FwSpec, JobIR
from dsl41.job_schedule import (
    Occurrence,
    ScheduleAbort,
    ScheduleInput,
    ScheduleResume,
    ScheduleTick,
)
from dsl41.oracle import Oracle
from dsl41.job_timer import JobTimer, JobTimerError
from dsl41.oracle_state import (
    LIVE_OR_QUEUED,
    Event,
    EventSource,
    JobRuntime,
    ProtectedRun,
    StatusObservation,
)
from dsl41.status_hook import StatusHooks
from dsl41.runner_adapters import (
    AdapterContext,
    Failed,
    FileWatcherAdapter,
    JobAdapter,
    Launch,
    ObservedAdapter,
    status_payload,
    job_log_paths,
)
from dsl41.runner_attempts import (
    FEED_STATUS,
    HOLD_INPUT,
    ORACLE_KILL,
    SET_ON_HOLD,
    UNSETTLED,
    AttemptTier,
    EngineTier,
    FollowUp,
    FollowUpStep,
    Replacement,
    follow_up_plan,
    oracle_input_for,
)
from dsl41.runner_admission import (
    ENGINE_REQUEST_ID_PREFIX,
    AdmissionRefused,
    Applied,
    ApplyResult,
    Attempt,
    DecisionIndex,
    DispatchKind,
    Envelope,
    Frontiers,
    OwedTerminal,
    RequestCollision,
    TimeHalfFault,
    TimeHalfStop,
    apply_attempt,
    classify_fault,
    dispatch_plan,
    fingerprint,
    fresh_event,
    report_quarantine,
    spawn_superseded,
    trial_apply,
)
from dsl41.runner_codes import Rejection
from dsl41.runner_clock import Clock, EngineError, ZeroDelayCycleError
from dsl41.idempotence import ENV_ATTEMPT, invocation_env
from dsl41.runner_environment import (
    RuntimeVariableError,
    inherited_environment,
    resolve_streams,
)
from dsl41.runtime_policy import PolicyRefused, resolve_job_shell
from dsl41.runner_config import (
    EngineSettings,
    OracleReading,
    RuntimeProfile,
    oracle_reading,
    switches_of,
)
from dsl41.runner_journal import (
    FailureLatch,
    Journal,
    OpenAttempt,
    accepted_stop_record,
    best_effort_report,
    outcome_end,
    dispatch_record,
    check_dispatch,
    discharged_record,
    UNWRITTEN_REMEDY,
    StoredStateRefused,
    decode_snapshot,
    encode_snapshot,
    follow_up_done,
    pending_record,
)
from dsl41.runner_history import run_history
from dsl41.runner_archive import STOP_DEADLINE_S, ArchiveWorker, Report
from dsl41 import runner_retention as retention
from dsl41.runner_ledger import STATE_MACHINE_VERSION, Proof
from dsl41.runner_procid import COOKIE_ENV, cookie, current_boot_id, invocation_tag
from dsl41.runner_store import Record
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_update import EngineUpdate, UpdateAnswer, UpdateRequest, now_of
from dsl41.runner_stops import STOP_IN_PROGRESS, AttemptFacts, EngineStops, Observer
from dsl41.semantics import ADAPTER_SWITCHES, SCHEDULER_SWITCHES, SemanticSwitches
from dsl41.semantics import DEFAULTS as DEFAULT_SWITCHES
from dsl41.state_machine import Executor, StatechartError
from dsl41.timezones import alias_table

#: floor for the zero-delay-cycle guard's same-instant event budget (`run_until_quiescent`'s
#: frontier-rule docstring): `max(INSTANT_BUDGET_FLOOR, 100 * len(catalog.jobs))`. A module
#: constant so tests can lower it without a new `rehearse_check` parameter (DL-211).
INSTANT_BUDGET_FLOOR: Final = 10_000

#: the most journal rows one prune step deletes; their derived rows go with them and are not
#: counted. The loop takes a backlog's steps one at a time when nothing is due, so no ready task
#: waits behind two (DL-543). A module constant so tests can lower it.
PRUNE_STEP: Final = 2000

#: The `off` reason of an engine with a store file and `archive_days` above 0 that was given no
#: archive worker: only `dsl41 run` arms one (DL-545).
UNARMED: Final = (
    "the archive is not armed for this engine: it was not started by `dsl41 run`, and pruning"
    " deletes without a copy"
)

#: How a file watch an update changed since its dispatch ends: stopped by the update, so the
#: interruption rule replaces it as it replaces a command the update stops (DL-566).
REPLACED: Final = AttemptOutcome("stopped", cause=UPDATE_STOP)


@dataclass
class _LiveRun:
    run_number: int
    task: asyncio.Task[None]
    #: the attempt's id, the `run_id` its `dispatch` record bound; None with no journal
    attempt: str | None = None
    watch_interval_s: int | None = None


@dataclass(frozen=True)
class Deferred:
    """A dispatch not launched at once: one startup owes, which the loop carries out once the
    due work is processed, or one an unsettled attempt of its job keeps back (DL-426). It is a pending start
    (`pending` is its `dispatch_pending` record's seq, None on an engine with no store) or a
    plan's replacement attempt (`plan` is the interrupted attempt's id, `step` the step's
    position, `attempt` the replacement's id). Each is durable before it waits, so a crash
    before its `dispatch` loses none (spec-wiring 1b)."""

    job: str
    run_number: int
    pending: int | None = None
    plan: str | None = None
    step: int = 0
    attempt: str | None = None
    ordinal: int = 1
    env: dict[str, str] = field(default_factory=dict)
    #: the cause of the stop the replacement follows, shown beside its status (DL-426)
    after: str | None = None

    @property
    def owes(self) -> str:
        """`start` for a pending start, `replacement` for a plan's (`explain`, DL-534)."""
        return "start" if self.plan is None else "replacement"


@dataclass
class _Plan:
    """A follow-up plan the engine is carrying out: the interrupted or ended attempt it answers,
    its steps as the `follow_up` record holds them, and its record's seq, which orders the
    plans a restart owes (spec-restart §6)."""

    attempt: str
    job: str
    run_number: int
    steps: list[dict[str, Any]]
    seq: int
    #: the end the plan's `outcome` record holds (`runner_journal.outcome_end`)
    ended: str | None = None
    time_before_terminal: datetime | None = None


@dataclass
class _Pending:
    """One input awaiting admission.

    A client's `request_id` rides from the moment the input is raised, because concurrency-model
    ss4 deduplicates BEFORE it stamps or indexes anything.

    `envelope` present marks an EXTERNALLY REQUESTED input, one that crossed the ss10 socket and
    named the revision it was composed against (concurrency-model ss0). Absent marks the engine's
    own input: a timer, a scheduler tick, an adapter completion, a reconciliation. `future`
    carries the requester's decision (ss4's second signal).

    A `request_id` of None marks an input the engine raised itself. It takes its identity in the
    log from the admission index, which is never looked up: nobody outside this process can retry
    it, and a per-incarnation counter would collide with the ids a previous incarnation left in
    the log.

    `ev` absent is a standalone time observation. ss4 admits it by the same rule.

    `source` is read only when `ev` is absent; an event carries its own (DL-68).

    `step` names the follow-up step this input performs: the plan's attempt id and the step's
    position. Its done mark is appended with the admission (spec-wiring 1b).

    `control` marks a lifecycle step the loop takes in queue order instead of admitting an
    input: `stop_requested` (SIGTERM, `engine stop`), whose `reply` is the lifecycle state the
    step left, or `abort_deadline` (spec-wiring 2b); `update`, an update request (`update`
    holds it, `answer` its answer), or `update_exit`, an attempt of the update's stop set that
    ended (`update` holds its job) (spec-reload); or `catch_up`, a restart's step (`restart`)."""

    at: datetime
    request_id: str | None
    ev: Event | None = None
    schedule: ScheduleInput | None = None
    source: EventSource | None = None
    envelope: Envelope | None = None
    future: asyncio.Future[ApplyResult] | None = None
    step: tuple[str, int] | None = None
    control: str | None = None
    reply: asyncio.Future[str] | None = None
    update: UpdateRequest | str | None = None
    answer: asyncio.Future[UpdateAnswer] | None = None
    #: a restart's catch-up step (`control` "catch_up"): an observation or the owed work, each
    #: taken in queue order before the barrier lifts (spec-restart §6, DL-433)
    restart: Callable[[], None] | None = None


def _without_frames(exc: Exception) -> Exception:
    """`exc` and the exceptions chained to it, stripped of their tracebacks so keeping it pins no
    frame."""
    seen: set[int] = set()
    links: list[BaseException | None] = [exc]
    while links:
        link = links.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        link.__traceback__ = None
        links += [link.__cause__, link.__context__]
    return exc


class _Do(Enum):
    """What the loop does next (DL-137, DL-150; DL-145 keeps the branch count).

    `Engine._next_work` decides the act once; `run_until_quiescent` carries it out once."""

    #: take the queue head -- an input already raised
    EVENT = auto()
    #: advance to the calendar tick and enqueue its STARTJOB(s)
    TICK = auto()
    #: fire the due oracle timer as a verbless time observation
    TIMER = auto()
    #: nothing more before the horizon: return what this call emitted
    QUIESCE = auto()
    #: block until `at` or queue activity, then choose again
    WAIT = auto()


@dataclass(frozen=True)
class _Work:
    """One choice and the instant it is about: the tick for TICK, the effective due instant for
    TIMER, the wake target for WAIT (None where the real domain waits on activity alone). EVENT
    and QUIESCE carry none."""

    do: _Do
    at: datetime | None = None


def _raise_if_failed(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            raise exc  # adapter bug: fail loudly, never guess


def adapter_switch(adapters: Mapping[str, JobAdapter], name: str) -> str | None:
    """The value of adapter switch `name` (`ADAPTER_SWITCHES`) that the wired adapter runs, or
    None when no adapter that reads it is wired (DL-258, DL-280).

    A name in `ADAPTER_SWITCHES` this function has no read for raises AssertionError, so a new
    `reader="fw"` entry cannot pass the drift gates unread."""
    fw = adapters.get("FW")
    if name == "fw-existence":
        return fw.existence if isinstance(fw, FileWatcherAdapter) else None
    if name in ADAPTER_SWITCHES:
        # ADAPTER_SWITCHES is closed by semantics.REGISTRY; each name has a read here (DL-280).
        raise AssertionError(f"adapter switch {name!r} has no read in runner.adapter_switch")
    return None


def refit_adapters(
    adapters: Mapping[str, JobAdapter],
    switches: SemanticSwitches,
    *,
    fw_default_interval_s: int | None = None,
) -> dict[str, JobAdapter]:
    """Refit FW switches and the default for later launches (DL-258, DL-469).

    An in-flight task keeps its adapter and interval until restart.
    """
    refit = dict(adapters)
    fw = refit.get("FW")
    if isinstance(fw, FileWatcherAdapter) and (
        fw.existence != switches.fw_existence
        or (fw_default_interval_s is not None and fw.default_interval_s != fw_default_interval_s)
    ):
        refit["FW"] = FileWatcherAdapter(
            default_interval_s=fw.default_interval_s
            if fw_default_interval_s is None
            else fw_default_interval_s,
            existence=switches.fw_existence,
        )
    return refit


def _engine_switches(
    profile: RuntimeProfile | None,
    semantics: SemanticSwitches | None,
    scheduler: Scheduler | None,
    adapters: Mapping[str, JobAdapter],
) -> SemanticSwitches:
    """The semantic switches an engine runs (DL-252).

    An engine over a run root runs its configuration's profile. `semantics` is for an engine
    with no profile; one that disagrees with the profile is refused. So is a scheduler built under another
    value of a switch it reads (DL-259, DL-260), since its calendars or start instants would
    fire under a reading the period and oracle do not use; the derived runtime profile reads
    those switches from the scheduler, so a launcher meets this before any durable write and this
    check is the backstop. The same holds for a wired adapter built under another value of a
    switch it reads (DL-258, DL-280), once a pin or `semantics` names a reading."""
    if profile is None:
        switches = semantics or DEFAULT_SWITCHES
    else:
        switches = switches_of(profile)
        if semantics is not None and semantics != switches:
            raise EngineError(
                f"semantic switches {semantics} disagree with the profile's {switches}"
                " (runner-design ss8a)"
            )
    if scheduler is not None:
        # only the switches the scheduler reads; another `ice-lookback` fires the same ticks
        for name in SCHEDULER_SWITCHES:
            if scheduler.semantics.value(name) != switches.value(name):
                raise EngineError(
                    f"the scheduler compiled under {name}="
                    f"{scheduler.semantics.value(name)}, the engine runs"
                    f" {switches.value(name)} (runner-design ss8a)"
                )
    if profile is not None or semantics is not None:
        for name in ADAPTER_SWITCHES:
            wired = adapter_switch(adapters, name)
            if wired is not None and wired != switches.value(name):
                raise EngineError(
                    f"the wired adapter runs {name}={wired}, the engine runs"
                    f" {switches.value(name)} (runner-design ss8a)"
                )
    return switches


def _engine_oracle(
    catalog: CatalogIR,
    profile: RuntimeProfile | None,
    semantics: SemanticSwitches | None,
    scheduler: Scheduler | None,
    adapters: Mapping[str, JobAdapter],
) -> Oracle:
    """The oracle an `Engine` reads its catalog through."""
    # SEM-35: the base zone and alias table the oracle reads a job's time attributes in. They
    # come from the configuration's profile, which every replay reads (`oracle_reading`), else
    # from the scheduler: both halves of one engine read a job's zone the same way (DL-62,
    # DL-253). Empty aliases read as absent.
    switches = _engine_switches(profile, semantics, scheduler, adapters)
    if profile is not None:
        # the zone and aliases from the profile; the switches as checked above
        reading = OracleReading(**{**oracle_reading(profile), "semantics": switches})
    else:
        reading = OracleReading(
            default_tz=scheduler.default_tz if scheduler is not None else None,
            tz_aliases=alias_table(scheduler.tz_aliases if scheduler is not None else None),
            semantics=switches,
        )
    return Oracle(catalog, **reading)


class Engine:
    """The ss4 single-writer engine loop over one Oracle.

    Surface: inject() external events and run_until_quiescent(horizon). The WAL journal precedes
    every feed (ss7); the ss5 scheduler and the ss10 control socket are event sources.
    `hold_open` keeps a real-domain loop waiting at quiescence: run mode serves the control
    socket until stopped, so "no work now" never means "no work can arrive" (ss10)."""

    def __init__(
        self,
        catalog: CatalogIR,
        *,
        clock: Clock,
        adapters: Mapping[str, JobAdapter],
        journal: Journal | None = None,
        run_root: Path | None = None,
        scheduler: Scheduler | None = None,
        enable_schedules: bool = False,
        hold_open: bool = False,
        profile: RuntimeProfile | None = None,
        fence: Proof | None = None,
        semantics: SemanticSwitches | None = None,
        machines: Executor | None = None,
        settings: EngineSettings | None = None,
    ) -> None:
        self.oracle: Oracle = _engine_oracle(catalog, profile, semantics, scheduler, adapters)
        self.clock = clock
        self.adapters = dict(adapters)  # job_type -> adapter; no BOX row
        self.journal = journal
        # Only outcomes already durable at recovery's opening can preempt a due limit.
        #: set once this engine fails, by its store's writer or by the engine itself; the
        #: control server and the status hook read it and say nothing more (DL-563)
        self.failure = journal.failure if journal is not None else FailureLatch()
        self.run_root = run_root
        self.control_socket: Path | None = None
        self.status_hooks: StatusHooks | None = None
        self.startup_env = dict(os.environ)
        self.startup_cwd = Path.cwd()
        self.boot_id = None if clock.virtual else current_boot_id()
        self.dispatches = journal.open.dispatches if journal is not None else {}
        self._dispatch_seq = 0
        self.scheduler = scheduler
        self._scheduled_resume: _Pending | None = None
        self._schedule_report_start: datetime | None = None
        if enable_schedules or scheduler is not None:
            opening = journal.position.last_at if journal is not None else None
            at = opening or clock.now()
            self.activate_schedules(
                at, ScheduleResume(opening=at, admission_floor=at, floor=at, genesis=True)
            )
        self.hold_open = hold_open
        #: Events the admission gate rejected. A quarantine is on `quarantined` only.
        self.drops: list[tuple[Event, str]] = []
        self.baseline_id = journal.baseline_id if journal is not None else ""
        self.frontiers = Frontiers()
        self._last_wall: datetime | None = None
        self._now_given = None if clock.virtual or journal is None else journal.position.last_at
        #: retries answered from the index rather than re-applied (CM-05)
        self.deduped: list[tuple[str, ApplyResult]] = []
        #: refused before admission (concurrency-model ss4), so this list is
        #: their only record: each event (None for a verbless input) and its refusal
        self.refused_inputs: list[tuple[Event | None, AdmissionRefused]] = []
        #: engine-made inputs quarantined live, each with the fault its dry apply met: logged with
        #: a rejected `engine_apply_faulted` decision, their time half applied (concurrency-model
        #: ss4); `rehearse` prints each one and fails
        self.quarantined: list[tuple[ApplyResult, Exception]] = []
        self._init_live_state()
        #: this engine's statechart executor (statechart-engine ss11): one worklist for every
        #: instance. Its machines are `ADMISSION`, one instance per request id in flight
        #: (DL-334), and `SUBSCRIPTION`, one per subscribe feed, started by the control server
        #: through `machines`. An engine given no executor makes its own
        self._machines = machines if machines is not None else Executor()
        #: the decision index, built here because it runs each request id in flight on this
        #: engine's executor
        self.decisions = DecisionIndex(self._machines)
        #: the configuration's runtime profile, the one the oracle reads under. None on an
        #: engine with no configuration (the bisimulation harness, a bare rehearsal)
        self.profile = profile
        #: this run root's `leader.lock` proof. The journal re-checks it before every append, and
        #: the FW adapter before every spool line it writes (`AdapterContext.fence`).
        self.fence: Proof | None = fence
        #: `engine.toml` (DL-424); None takes no snapshot and prunes nothing
        self.settings = settings
        #: the configuration rev the engine runs, and the one its trace opens under
        self.config_rev = 0
        self.source_capture: dict[str, str] = {}
        self.launch_settings: dict[str, object] = {}
        self.reread_source: str | None = None
        self.trace_rev: int | None = None
        #: the clock instant and journal seq of the last snapshot this engine took
        self._snapshot_at: datetime | None = None
        self._snapshot_seq = 0
        #: the prune bound of the last snapshot while journal rows below it remain: the loop
        #: takes one more step against it each time nothing is due (DL-543). Not stored: a
        #: restart's next snapshot reads a bound of its own
        self._prune_owed: int | None = None
        #: the archive worker (DL-545): None prunes as DL-543 does. With one, a snapshot round
        #: asks it to copy and verify below the bound, and only its reports owe prune steps
        self.archive: ArchiveWorker | None = None
        #: the archive round the last snapshot asked for, and that round's bound; a report of
        #: another round owes nothing
        self._archive_round = 0
        self._archive_bound: int | None = None
        #: the highest seq the worker verified in this run, and why the archive stopped (None
        #: while it works); not stored: a restart verifies again
        self._archive_verified: int | None = None
        self._archive_stopped: str | None = None
        #: the count of the root's histories in the archive and the last seq of the newest
        #: list it recorded, as the last report said; None before one
        self._archive_lineage: tuple[int | None, int | None] | None = None
        #: the run root's file retention (DL-557): when the last round began on the engine's
        #: clock, that round with its owed entries, and its listing worker. Not stored: a
        #: restart forgets what is owed, and its first snapshot begins a round
        self._retention_began: datetime | None = None
        self._retention: retention.Round | None = None
        self._retention_worker: retention.RetentionWorker | None = None
        #: the run history the snapshot this engine restarted from carried; each snapshot
        #: continues it with the trace since (`runner_history.run_history`)
        self.restored_runs: dict[str, list[dict[str, Any]]] = {}
        #: the journal seq of that snapshot, None on an engine that restarted from none: a fact
        #: for the `history` read; nothing the engine decides reads it, and it is not stored
        #: (DL-540)
        self.restored_seq: int | None = None
        #: the job rows that snapshot restored: they number a job's next run when retention
        #: emptied its history
        self.restored_rows: dict[str, JobRuntime] = {}
        #: True from the oracle's apply of an attempt until its records are appended and every
        #: start it decided has its `dispatch`: the store then lacks what the oracle holds, and
        #: no snapshot may be taken. A dispatch that raises leaves it True
        self._applying = False
        #: a restart's barrier record (`runner_startup`), which the loop runs once the catch-up
        #: has taken effect; None on an engine that is not recovering. While it is set, a start an input
        #: decides is owed, not launched: the recovery barrier holds it until the due work has
        #: run (DL-425)
        self.recovery: Callable[[], None] | None = None
        #: set once the engine has recorded `engine started`: at genesis, or by the loop at the
        #: end of a restart's recovery
        self.started = asyncio.Event()
        #: this engine start's token, recorded in `engine started`
        self.instance = uuid.uuid4().hex
        #: the run root's identity, written at genesis: the first half of the process cookie of
        #: every command attempt (`runner_procid.cookie`, spec-restart §3). An engine with no
        #: store has one of its own
        root = journal.root_id if journal is not None else None
        self.root_id: str = root if root is not None else uuid.uuid4().hex
        self._init_tiers(settings or EngineSettings())
        # a set latch ends the loop at its next turn, wherever it was set (DL-563)
        self.failure.bind(self._leave_on_failure, self._report_later)

    def _init_tiers(self, settings: EngineSettings) -> None:
        """The attempt and engine lifecycle tiers on this engine's executor (spec-wiring 2b,
        DL-426), and what the engine keeps of their attempts and plans."""
        #: the applied configuration's `non-idempotent.toml` names (DL-424)
        self.marked: frozenset[str] = frozenset()
        self.stops = EngineStops(self)
        self.attempts = AttemptTier(self.stops, machines=self._machines)
        self.lifecycle = EngineTier(self.stops, self.attempts)
        #: the starts an unsettled attempt of their job keeps back, each durable as
        #: `dispatch_pending` when the engine has a store
        self._held_starts: list[Deferred] = []
        #: observed attempts by run id, and each job's latest
        self._facts: dict[str, AttemptFacts] = {}
        self._job_attempt: dict[str, str] = {}
        #: the observed adapter tasks by task id, with their attempt's run id
        self._observed_tasks: dict[int, str] = {}
        #: the follow-up plans being carried out, by the attempt they answer
        self._plans: dict[str, _Plan] = {}
        #: the `Interrupted` evidence of each held job's interrupted attempt, until its next
        #: start (spec-crash)
        self.evidence: dict[str, dict[str, Any]] = {}
        #: the restart's catch-up steps still queued: the barrier lifts only once none is left
        #: (spec-restart §6)
        self._catch_up = 0
        #: the attempts a restart found open, until they are forgotten
        self._restored: set[str] = set()
        #: by job, the seq of the latest committed `config applied` whose `changed` names it,
        #: since the oldest watch this engine may take up was dispatched (`changed_since`,
        #: DL-566)
        self.changed_at: dict[str, int] = {}
        #: the journal's last instant at a restart: what startup's feeds are stamped no earlier
        #: than
        self.resume_at: datetime | None = None
        #: the shutdown record the lifecycle chose, the exit code once STOPPED, whether the
        #: record is written, and the event set once the engine has left (spec-drain)
        self._leaving: tuple[str, tuple[str, ...]] | None = None
        self.exit_code: int | None = None
        self.shutdown_recorded = False
        #: whether a loop turn or an admission raised the failure latch's cause to its caller;
        #: the shutdown reports a cause none raised (DL-563)
        self._cause_raised = False
        self.stopped = asyncio.Event()
        #: the update tier's engine side (spec-reload): the request in flight and its stops
        self.update = EngineUpdate(self)

    # ---- the attempt and lifecycle tiers (spec-wiring 2b)

    def wake(self) -> None:
        """Wake a real-domain loop that waits on activity: a tier moved."""
        self._activity.set()

    def attempt_facts(self, attempt: str) -> AttemptFacts:
        return self._facts[attempt]

    def fail(self, fault: Exception) -> None:
        """A fault raised outside any task, by a tier's timer or a done callback: it sets the
        latch, and the loop raises the latch's cause at its next turn (DL-563)."""
        self.failure.set(fault)
        self.wake()

    @staticmethod
    def _report_later(fault: Exception) -> None:
        """A fault after the first: the latch keeps the first as its cause (DL-563)."""
        best_effort_report(f"dsl41: a further failure after the first: {fault!r}")

    def _leave_on_failure(self, cause: Exception) -> None:
        """The latch was set: the loop raises `cause` at its next turn, so a failed engine
        never runs on (DL-563)."""
        self.wake()

    async def _latching[**P, T](
        self, work: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """Run `work`, a step of the engine whose exception ends the engine: the loop, or an
        adapter task the loop's settle re-raises. The exception sets `failure` where it is
        first seen, before any other task runs (DL-563); a cancellation does not. `work` is
        called here, so a task cancelled before its first step leaves no coroutine behind."""
        try:
            return await work(*args, **kwargs)
        except ScheduleAbort as abort:
            original = abort.original
        except Exception as exc:
            self.failure.set(exc)
            raise
        self.failure.set(original)
        raise original

    def adopt_attempt(self, facts: AttemptFacts, *, observed: bool = True) -> None:
        """Instantiate an attempt a restart found open, under its run id, in SPAWNING, before
        the loop's first step (spec-restart §2). A file watch the restart quarantines
        (`observed` False) has no attempt instance."""
        if observed:
            self.attempts.dispatch(facts.run_id)
        self._facts[facts.run_id] = facts
        self._job_attempt[facts.job] = facts.run_id
        self._restored.add(facts.run_id)

    def quarantine(self, run_id: str, reason: str) -> None:
        """A restart could not trust the attempt's records: it ends with one `unobservable`
        outcome whose cause is `quarantined` and whose note is the reason, committed or kept by
        an update in STOPPING as any outcome is; the interruption rule's plan holds the job
        wherever it would rerun or hold. What carried the run root's marker was ended before the
        catch-up (spec-restart §3, DL-580). The engine runs on (spec-restart §7, DL-433)."""
        facts = self._facts[run_id]
        outcome = AttemptOutcome("unobservable", cause=QUARANTINED, note=reason)
        best_effort_report(
            f"dsl41: {facts.job}.{facts.run_number}.{facts.ordinal}: quarantined: {reason}"
        )
        if self.attempts.knows(run_id):
            self.attempts.engine_died(run_id, outcome)
        else:
            self.record_outcome(run_id, outcome)  # a file watch has no attempt instance

    def request_stop(self) -> asyncio.Future[str]:
        """SIGTERM or `engine stop`: queue `stop_requested` as a step of the single writer, so
        each input is admitted wholly before it or wholly after it. The answer is the lifecycle
        state the step left (spec-wiring 2b)."""
        reply: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._push(
            _Pending(at=self.now_present(), request_id=None, control="stop_requested", reply=reply)
        )
        return reply

    @property
    def catching_up(self) -> bool:
        """Whether a restart's catch-up still has steps queued (spec-restart §6)."""
        return self._catch_up > 0

    def catch_up(self, step: Callable[[], None]) -> None:
        """Queue one restart catch-up step, taken in queue order before the barrier lifts and
        before any time advance: stamped at the journal's last instant, so it sorts ahead of
        every request (spec-restart §6, §8)."""
        at = self.resume_at or self.clock.now()
        self._catch_up += 1
        self._push(_Pending(at=at, request_id=None, control="catch_up", restart=step))

    def _drop_catch_up(self) -> None:
        """A stop during the catch-up ends the engine with `shutdown_during_startup`: the steps
        not taken are dropped, and the next restart takes them again (spec-restart §8, DL-428)."""
        if self._catch_up:
            self._queue[:] = [item for item in self._queue if item[2].restart is None]
            heapq.heapify(self._queue)
            self._catch_up = 0

    def post_control(self, name: str) -> None:
        """Queue a lifecycle step that a timer raised (`abort_deadline`)."""
        self._push(_Pending(at=self.now_present(), request_id=None, control=name))

    def request_update(self, request: UpdateRequest) -> asyncio.Future[UpdateAnswer]:
        """Queue an update request as one step of the single writer; the answer is its decision
        (spec-reload). Its `applied` future resolves once the update applied."""
        answer: asyncio.Future[UpdateAnswer] = asyncio.get_running_loop().create_future()
        self._push(
            _Pending(
                at=self.now_present(),
                request_id=None,
                control="update",
                update=request,
                answer=answer,
            )
        )
        return answer

    def post_update_exit(self, job: str | None) -> None:
        """Queue the end of a stop-set attempt for the update tier (None: a look whether the
        stop set is down), as a step of the single writer, so an update applies only in the
        loop and never inside an admission. While a restart recovers, it is stamped after
        everything queued, so every recovered feed is taken first (spec-restart §6)."""
        at = self.now_present()
        if self.recovery is not None:
            at = max([at, self.resume_at or at, *(item[0] for item in self._queue)])
        self._push(_Pending(at=at, request_id=None, control="update_exit", update=job))

    def now_present(self, *, remember: bool = True, wall: datetime | None = None) -> datetime:
        """Present stamps keep the raw virtual clock and the admitted real clock (DL-493)."""
        wall = self.clock.now() if wall is None else wall
        return wall if self.clock.virtual else self.now_admitted(remember=remember, wall=wall)

    def now_admitted(self, *, remember: bool = True, wall: datetime | None = None) -> datetime:
        """Engine time: real stamps hold at the last value given (DL-493).

        A read with `remember=False` observes without giving a stamp. `wall` lets the loop
        and status use one wall reading for both their raw and admitted clocks.
        """
        wall = self.clock.now() if wall is None else wall
        now = now_of(wall, self.frontiers.at)
        if self.clock.virtual:
            return now
        now = max(now, self._now_given or now)
        if remember:
            self._note_clock_step(wall, now)
            self._now_given = now
        return now

    def _note_clock_step(self, wall: datetime, until: datetime) -> None:
        """Report the first reading in a hold and each backward step there (DL-493)."""
        previous = self._last_wall
        if wall < until:
            if previous is None or previous >= until or wall < previous:
                best_effort_report(
                    "dsl41: WARNING: wall clock behind engine time:"
                    f" wall={wall.isoformat()} until={until.isoformat()}"
                    f" gap_s={(until - wall).total_seconds()}"
                )
        self._last_wall = wall

    async def _update_step(self, pending: _Pending) -> None:
        """Take one queued update step; an application it reaches is finished inside it: one
        time advance is fed, so the queue scan the swap owes runs first (DL-427), then the
        outcomes kept back are committed and the held starts released. An admission with
        nothing to stop applies and commits inside `admit`, before its answer is set and
        before anything here yields (DL-560)."""
        update = self.update
        update.direct = True
        handed: tuple[Intent, ...] = ()
        try:
            if pending.control == "update":
                assert isinstance(pending.update, UpdateRequest) and pending.answer is not None
                answer, handed = update.admit(pending.update)
                # a client that gave up on the decision cancelled its future; the step runs in
                # full all the same, and a retry under the request id is answered from the store
                if not pending.answer.done():
                    pending.answer.set_result(answer)
            else:
                assert pending.update is None or isinstance(pending.update, str)
                update.ended(pending.update)
        finally:
            update.direct = False
        if update.tier is not None and not handed:
            handed = update.tier.look()
        from dsl41.reload_update import ADVANCE_TIME, FINISH

        for intent in handed:
            if intent.name == ADVANCE_TIME:
                await self._admit_and_apply(_Pending(at=self.now_admitted(), request_id=None))
            else:
                assert intent.name == FINISH
                update.finish()

    def refit_adapters(self) -> None:
        """Refit future FW launches to the applied profile, then check its switches
        (runner-design ss8a, DL-469)."""
        self.adapters = refit_adapters(
            self.adapters,
            self.oracle.semantics,
            fw_default_interval_s=None
            if self.profile is None
            else max(1, round(self.profile.fw_default_interval_us / 1_000_000)),
        )
        _engine_switches(self.profile, None, None, self.adapters)

    def takes_up(self, job: str, run_number: int) -> bool:
        """Whether a task an update cancelled is launched again: its job is in the applied
        catalog with an adapter, and its run is still live."""
        job_ir = self.oracle.catalog.jobs.get(job)
        return (
            job_ir is not None
            and job_ir.job_type in self.adapters
            and spawn_superseded(self.oracle.store.job.get(job), run_number) is None
        )

    def resume_cancelled(
        self, job: str, run_number: int, run_id: str | None, *, take_up: bool
    ) -> None:
        """A task the update cancelled (a file watch): taken up when the application chose to
        and it still qualifies now, after the application's time advance (`takes_up`), at the
        one place a restart takes a watch up too (`take_up_watch`, DL-566); else its attempt is
        closed once with no plan (DL-526)."""
        # the update needs a store, and a cancelled task's attempt has no outcome yet
        assert self.journal is not None and run_id is not None
        if take_up and self.takes_up(job, run_number):
            self.take_up_watch(self.journal.open.attempts[run_id])
            return
        at = self.now_present()
        self.journal.append(
            outcome_record(run_id, job, run_number, "stopped", {}, at, cause=UPDATE_STOP),
            plan_record(run_id, job, run_number, "none", [], at),
        )

    def note_changed(self, seq: int, changed: Collection[str]) -> None:
        """A committed `config applied` record at `seq` names `changed` (DL-566)."""
        for job in changed:
            self.changed_at[job] = seq

    def changed_since(self, job: str, seq: int) -> bool:
        """Whether a committed `config applied` record after `seq`, an attempt's dispatch,
        names `job` changed: what the applications recorded, never a comparison of two
        definitions (DL-566)."""
        return self.changed_at.get(job, 0) > seq

    def replaces(self, attempt: OpenAttempt) -> bool:
        """Whether the open attempt is replaced where it is taken up: it is a file watch's, and
        an update changed its job since its dispatch (DL-566). Another task the attempt tier
        does not run (a test stand-in's command) is taken up as before."""
        job_ir = self.oracle.catalog.jobs[attempt.job]
        return job_ir.job_type == "FW" and self.changed_since(attempt.job, attempt.seq)

    def take_up_watch(self, attempt: OpenAttempt) -> None:
        """The one place a file watch's open attempt is taken up: after an update's application
        (`resume_cancelled`) and at a restart (`runner_startup._resume_watch`). Evidence belongs
        to an attempt, and an attempt to one definition (DL-566). A watch's attempt whose job an
        update changed since its dispatch is replaced (`replaces`): closed once as stopped by
        the update, with the interruption rule's plan in the same transaction, so a new attempt
        of the run follows under the applied rev, its own spool and an empty log, or the watch is
        held at the attempt limit. The decision is by job type: any other attempt, and any other
        task the attempt tier does not run, is resumed under its run id from the spool its
        dispatch recorded. A draining engine takes nothing up: the open attempt and its log are
        left to the restart, which decides the same way (DL-565)."""
        if self.draining:
            return  # left to the restart, as a watch the drain cancelled (DL-565)
        if self.replaces(attempt):
            # a task the attempt tier does not run has no facts until its outcome
            self._facts[attempt.attempt] = facts_of(attempt)
            self.record_outcome(attempt.attempt, REPLACED)
            return
        job_ir = self.oracle.catalog.jobs[attempt.job]
        # a store holds a run root, and every watch dispatched under one names its spool
        assert attempt.spool is not None
        self._launch(
            job_ir,
            attempt.run_number,
            self.adapters[job_ir.job_type],
            run_id=attempt.attempt,
            spool=Path(attempt.spool),
            ordinal=attempt.ordinal,
        )

    def replacement_plan(self, attempt: OpenAttempt) -> FollowUp:
        """The plan `take_up_watch` would commit now for a watch an update changed (DL-566)."""
        return self._plan(
            attempt.job, attempt.run_number, attempt.ordinal, attempt.attempt, REPLACED
        )

    async def _control(self, pending: _Pending) -> None:
        """Take one queued lifecycle, update or catch-up step."""
        if pending.restart is not None:
            self._catch_up -= 1
            pending.restart()
            return
        if pending.control in ("update", "update_exit"):
            await self._update_step(pending)
            return
        if pending.control == "stop_requested":
            settings = self.settings or EngineSettings()
            self.lifecycle.stop_requested(
                DrainRequest(
                    time.monotonic(), settings.grace_term_s, settings.grace_kill_s, self._kill_s()
                )
            )
            if self.lifecycle.state == "STOPPED":
                self._drop_catch_up()
            # the engine logs each stop request it takes once, for an operator; a line that
            # cannot be made is dropped (DL-602)
            with contextlib.suppress(Exception):
                best_effort_report(f"dsl41: stop requested: {self.lifecycle.state}")
        else:
            self.lifecycle.abort_deadline()
        if pending.reply is not None and not pending.reply.done():
            pending.reply.set_result(self.lifecycle.state)

    def _kill_s(self) -> float:
        """The longest KILLJOB sequence a wrapper may still run: `5(n-1)` seconds for the
        longest list a stopping attempt's `kill` line carried (DL-462, DL-576)."""
        return max(
            (
                5.0 * (len(facts.kill_line) - 1)
                for attempt, facts in self._facts.items()
                if facts.kill_line
                and self.attempts.knows(attempt)
                and self.attempts.state(attempt) == "STOPPING"
            ),
            default=0.0,
        )

    @property
    def draining(self) -> bool:
        """Whether the engine is draining or has stopped: nothing is dispatched and a control
        mutation is refused with `engine_draining` (spec-drain)."""
        return self.lifecycle.state in ("DRAINING", "STOPPED")

    def journal_lifecycle(self, event: str) -> None:
        """The lifecycle's own record: `draining`, with the attempts it stops."""
        # Only start_run/resume_run engines can drain; play_once never requests a stop (DL-426).
        assert self.journal is not None
        unsettled = self.attempts.unsettled()
        # the stops the attempts already take (an oracle's kill) are theirs; the drain's
        # own stop goes to the rest (DL-426)
        stops = {a: cause for a in unsettled if (cause := self._stop_cause(a)) is not None}
        fields = {"unsettled": list(unsettled), "stops": stops} if unsettled else {}
        self.journal.engine(event, self.now_present(), **fields)

    @property
    def leaving_record(self) -> str | None:
        """The shutdown record the lifecycle chose at STOPPED, None before."""
        return None if self._leaving is None else self._leaving[0]

    def leave(self, record: str, unsettled: tuple[str, ...]) -> None:
        """The lifecycle reached STOPPED: the loop writes `record` and leaves at its next turn."""
        self._leaving = (record, unsettled)

    def stop_cause(self, attempt: str) -> str | None:
        """The cause of the stop the attempt is taking, None when it takes none."""
        return self._stop_cause(attempt)

    def _stop_cause(self, attempt: str) -> str | None:
        """The cause of the stop an attempt the tier still holds is taking, or None."""
        if not self.attempts.knows(attempt):
            return None
        record = self.attempts.machines.data(self.attempts.key(attempt))
        cause: str | None = record.cause
        return cause

    def _answer_owed(self) -> bool:
        """Whether a request queued and due is still unanswered: STOPPED is taken only once each
        has its answer, a mutation its durable `engine_draining` rejection and a stop the
        state (spec-drain)."""
        now = self.now_present(remember=False)
        return bool(self._queue) and self._queue[0][0] <= now

    def _finish_leaving(self) -> None:
        """Write the shutdown record, then the snapshot that covers it when the drain ended
        (spec-wiring 2b: none at `shutdown_during_startup`), and mark the engine stopped. A
        snapshot taken before the record would let a crash between them hide the drain from
        the restart's fold; covering the record, the two are one durable step for it."""
        # EngineStops.exit_process follows a lifecycle stop; play_once requests none (DL-426).
        assert self.journal is not None
        # Each ENGINE_LIFECYCLE exit calls leave before exit_process (DL-426).
        assert self._leaving is not None
        # The loop returns after this call; startup error paths tear down instead (DL-428).
        assert not self.shutdown_recorded
        record, unsettled = self._leaving
        fields: dict[str, Any] = {}
        if unsettled:
            # each unsettled attempt with the cause of the stop it was taking, which the
            # restart adopts it with (DL-426)
            fields["unsettled"] = list(unsettled)
            fields["stops"] = {a: self._stop_cause(a) for a in unsettled}
        self.journal.engine(record, self.now_present(), **fields)
        self.shutdown_recorded = True
        drained = record != "shutdown_during_startup"
        if drained and self.settings is not None and self.at_applied_boundary:
            self.take_snapshot()
        self.stops.cancel_all()
        self.stopped.set()

    def cancel_unobserved(self) -> None:
        """The drain cancels every live task the attempt tier does not run: the file watchers.
        Each keeps its open attempt, which the restart resumes from `watch.jsonl`."""
        for job, live in list(self._live.items()):
            if live.attempt not in self._facts:
                self.cancel_and_reap(job, live.attempt)

    def cancel_and_reap(self, job: str, attempt: str | None) -> int | None:
        """Cancel a matching task and queue its collection by `_settle` (spec-wiring 2b).
        The caller must ensure the task is outside the attempt tier.
        Return its run number, or None when no matching task is live."""
        live = self._live.get(job)
        if live is None or live.attempt != attempt:
            return None
        del self._live[job]
        live.task.cancel()
        self._reaping.append(live.task)
        return live.run_number

    def record_outcome(self, attempt: str, outcome: AttemptOutcome) -> None:
        """An observed attempt ended: journal its outcome and the interruption rule's plan in
        one transaction, under the applied catalog and marked set, then carry the plan out
        (a restart's observations too). An attempt an update in STOPPING
        is stopping keeps its outcome back until the update applied (spec-wiring 2b, the
        interruption rule's step 1)."""
        facts = self._facts[attempt]
        if self.update.keeps(attempt, facts.job, outcome):
            self.update.keep(attempt, facts.job, outcome)  # settles it when its stop is done
            return
        self.commit_outcome(attempt, outcome)

    def plan_for(self, attempt: str, outcome: AttemptOutcome) -> FollowUp:
        """The interruption rule's plan for an ended attempt, under the catalog, the marked set
        and the rows as they are now (spec-wiring 2b)."""
        facts = self._facts[attempt]
        return self._plan(facts.job, facts.run_number, facts.ordinal, attempt, outcome)

    def _plan(
        self, job: str, run: int, ordinal: int, attempt: str, outcome: AttemptOutcome
    ) -> FollowUp:
        row = self.oracle.store.job.get(job)
        job_ir = self.oracle.catalog.jobs.get(job)
        return follow_up_plan(
            outcome,
            job=job,
            run_number=run,
            attempt=ordinal,
            in_catalog=job in self.oracle.catalog.jobs,
            live_run=None if row is None else (row.run_number, row.status),
            marked=job in self.marked,
            run_id=attempt,
            quarantined=outcome.note if outcome.cause == QUARANTINED else None,
            cmd_semantics=job_ir.sem if job_ir is not None and job_ir.job_type == "CMD" else None,
            schedule_halted=row is not None and row.schedule_halt is not None,
        )

    def commit_outcome(
        self, attempt: str, outcome: AttemptOutcome, plan: FollowUp | None = None
    ) -> None:
        """Journal an ended attempt's outcome with its plan, and carry the plan out. `plan` is
        one chosen earlier (an update's, chosen at its application); else it is chosen now."""
        facts = self._facts[attempt]
        job, run = facts.job, facts.run_number
        plan = plan if plan is not None else self.plan_for(attempt, outcome)
        terminal = plan.kind in ("complete", "hold")
        at = self.now_present()
        steps = [self._step_body(facts, step, outcome) for step in plan.steps]
        extra: dict[str, Any] = {}
        for step in plan.steps:
            if step.effect == SET_ON_HOLD:
                # a quarantine's note only: the evidence keeps its shape otherwise
                evidence = asdict(step.detail)
                extra["evidence"] = {k: v for k, v in evidence.items() if k != "note" or v}
                self.evidence[job] = {**extra["evidence"], "run_number": run}
        # Observed facts come from a stored dispatch or resume_run (spec-wiring 2b).
        assert self.journal is not None
        ended = outcome_record(
            attempt, job, run, outcome.kind, _evidence_of(outcome), at, cause=outcome.cause
        )
        end = outcome_end(ended.payload)
        time_before_terminal = None
        if (opened := self.journal.open.attempts.get(attempt)) is not None and opened.protects_stop:
            extra["stop_cause"] = opened.stop
        elif facts.reconciled and terminal:
            frontier = self.frontiers.at or self.resume_at or at
            time_before_terminal = self._reconcile_feed_at(end, frontier, at)
            extra["time_before_terminal"] = time_before_terminal.isoformat()
        planned = plan_record(attempt, job, run, plan.kind, steps, at, **extra)
        seq = self.journal.append(ended, planned, stop_oracle=self.oracle)
        if facts.reconciled and terminal and self.catching_up:
            return  # the owed step queues all recovered feeds in durable plan order
        self._plans[attempt] = _Plan(
            attempt, job, run, steps, seq, ended=end, time_before_terminal=time_before_terminal
        )
        self.perform_plan(attempt)

    def _step_body(
        self, facts: AttemptFacts, step: FollowUpStep, outcome: AttemptOutcome
    ) -> dict[str, Any]:
        """One plan step as the `follow_up` record holds it."""
        job, run = facts.job, facts.run_number
        if step.effect == FEED_STATUS:
            payload: dict[str, Any] = {"job": job, "run_number": run}
            payload |= status_payload(step.detail, where=f"the plan for {job}.{run}")
            dropped = None if outcome.record is None else outcome.record.dropped
            if dropped and "ended_at" in dropped:
                # the outcome's end is the journal's time: a recovered feed that carries it names
                # where it came from (DL-582)
                payload["dropped"] = list(dropped)
            return {"step": "feed", "payload": payload}
        if step.effect == SET_ON_HOLD:
            # the interruption hold, one oracle transition (DL-424)
            held = status_payload(HOLD_INPUT, where=f"the plan for {job}.{run}")
            return {
                "step": "hold",
                "payload": {"job": job, "run_number": run, **held, "hold": True},
            }
        replacement: Replacement = step.detail
        # A retry's label names the interpreted exit; interruption labels keep their cause
        # (DL-485). A natural dispatch plan can only replace an integer exit.
        after = (
            f"exit {oracle_input_for(outcome)}"
            if outcome.kind == "natural"
            else outcome.cause or outcome.kind
        )
        return {
            "step": "dispatch",
            "attempt": replacement.run_id,
            "ordinal": replacement.ordinal,
            # the same invocation, a new attempt (spec-crash); its dispatch mints its own cookie
            "env": {
                **{k: v for k, v in facts.env.items() if k != COOKIE_ENV},
                ENV_ATTEMPT: str(replacement.ordinal),
            },
            "after": after,
        }

    def perform_owed_plans(self) -> None:
        """Take up each unfinished step the engine has yet to queue, in plan sequence order
        (spec-restart §6, item 2). A watch can complete during catch-up and queue its own
        plan's single step before this pass (DL-426)."""
        assert self.journal is not None
        queued = {pending.step for _, _, pending in self._queue}
        owed = [
            plan
            for plan in self.journal.open.plans.values()
            if plan.attempt not in self._plans and (plan.attempt, 0) not in queued
        ]
        for plan in sorted(owed, key=lambda p: p.seq):
            self._plans[plan.attempt] = _Plan(
                plan.attempt,
                plan.job,
                plan.run_number,
                [dict(step) for step in plan.steps],
                plan.seq,
                ended=plan.ended,
                time_before_terminal=(
                    datetime.fromisoformat(plan.time_before_terminal)
                    if plan.time_before_terminal is not None
                    else None
                ),
            )
        for plan in sorted(owed, key=lambda p: p.seq):
            self.perform_plan(plan.attempt)

    def perform_plan(self, attempt: str) -> None:
        """Carry out the one effect of `attempt`'s plan, or finish an empty plan (DL-426). A feed
        or a hold is an input whose admission marks the step done; a replacement is dispatched
        with its done mark, deferred while the engine recovers, and left to the restart while
        it drains."""
        plan = self._plans[attempt]
        if not plan.steps:
            self._plan_finished(attempt)
            return
        position = 0  # a plan other than `none` has exactly one step (`check_plan`, DL-585)
        step = plan.steps[position]
        if step["step"] == "dispatch":
            if self.draining:
                # the dispatch waits for the restart's owed plans; the attempt is settled
                self._plan_finished(attempt)
                return
            item = Deferred(
                plan.job,
                plan.run_number,
                plan=attempt,
                step=position,
                attempt=str(step["attempt"]),
                ordinal=int(step["ordinal"]),
                env=dict(step.get("env") or {}),
                after=step.get("after"),
            )
            if self.recovery is not None:
                self.defer(item, after=self.resume_at or self.clock.now())
            else:
                self._discharge(item)
            return
        # In the real domain a recovered feed keeps its recorded end between the frontier and
        # now; an attempt with no recorded end takes the frontier (DL-493, spec-restart §4).
        # The end rides on the input as evidence too (the history's duration)
        payload = dict(step["payload"])
        source = payload.pop("dropped", None)
        wall = self.clock.now()
        now = self.now_present(remember=self.recovery is None, wall=wall)
        frontier = self.frontiers.at or self.resume_at or now
        if self.recovery is None:
            at = max(now, frontier)
        else:
            if plan.time_before_terminal is None:
                at = self._reconcile_feed_at(plan.ended, frontier, now)
            else:
                at = max(frontier, plan.time_before_terminal)
            if plan.ended is not None:
                payload["ended_at"] = plan.ended
                if source is not None:
                    payload["dropped"] = source
        event = Event(at=at, kind="STATUS", payload=payload)
        if self.recovery is None:
            self._enqueue(event, source="adapter", step=(attempt, position))
        else:
            self._enqueue(event, source="reconcile", step=(attempt, position))

    def _reconcile_feed_at(self, ended: str | None, frontier: datetime, now: datetime) -> datetime:
        if ended is None:
            return frontier
        at = max(datetime.fromisoformat(ended), frontier)
        return at if self.clock.virtual else min(at, now)

    def _step_done(self, attempt: str) -> None:
        """The plan's one effect and its done mark are durable: finish the plan (DL-426)."""
        if attempt in self._plans:
            self._plan_finished(attempt)

    def _plan_finished(self, attempt: str) -> None:
        """The plan is done: the attempt is settled, and the starts it kept back may go
        (DL-426)."""
        plan = self._plans.pop(attempt)
        facts = self._facts.get(attempt)
        if facts is not None:
            facts.finished = True
        if self.attempts.knows(attempt):
            self.attempts.plan_done(attempt)
        self._forget_if_over(attempt)
        self._release(plan.job)

    def _task_done(self, task: asyncio.Task[None]) -> None:
        """An observed attempt's adapter task is over: its wrapper has exited."""
        attempt = self._observed_tasks.pop(id(task), None)
        if attempt is not None and attempt in self._facts:
            self._facts[attempt].exited = True
            self._forget_if_over(attempt)

    def attempt_of_run(self, job: str, run_number: int) -> str | None:
        """The run id of run `run_number` of `job`'s latest attempt: the observed one the
        attempt tier holds, else the live task's; None when the run has neither."""
        observed = self._job_attempt.get(job)
        if observed is not None and self._facts[observed].run_number == run_number:
            return observed
        live = self._live.get(job)
        return live.attempt if live is not None and live.run_number == run_number else None

    def owned_run(self, job: str) -> int | None:
        """The run number of `job`'s attempt whose process the engine still owns, whatever the
        row says and whichever run it is: an observed attempt not yet ENDED, whose wrapper has
        not exited (DL-576), else a live task the attempt tier does not run; None when there is
        none. A job has one such attempt at a time (`_must_wait`), and an update stops it
        (DL-525)."""
        tier = self.attempts
        for attempt, facts in self._facts.items():
            if facts.job == job and tier.knows(attempt) and tier.state(attempt) in UNSETTLED:
                return facts.run_number
        live = self._live.get(job)
        return live.run_number if live is not None and live.attempt not in self._facts else None

    def owned_runs(self) -> dict[str, int]:
        """Each job with a process the engine still owns, with that process's run
        (`owned_run`), by job in name order: what an update's admission and `reread`'s
        forecast read as owned (DL-525, DL-559)."""
        jobs = {facts.job for facts in self._facts.values()} | self._live.keys()
        return {job: run for job in sorted(jobs) if (run := self.owned_run(job)) is not None}

    def blocked(self, job: str) -> str | None:
        """The unsettled attempt of `job` that keeps the job's next dispatch back; None when
        there is none. An attempt settles only once its plan is done, after its wrapper exited
        and its record was read, so every stop still in progress is one (DL-426, DL-576). Only
        a start waits for it: a plan's replacement waits for nothing (`_discharge`)."""
        tier = self.attempts
        for attempt, facts in self._facts.items():
            if facts.job != job or not tier.knows(attempt):
                continue
            if tier.is_unsettled(attempt):
                return attempt
        return None

    def _must_wait(self, job: str, run_number: int) -> bool:
        """Whether a start of `job` the oracle still wants waits for an unsettled attempt of the
        job (`blocked`). One live attempt per job: an injected INACTIVE (DL-235) leaves the earlier
        run live in the shell while the oracle's row is not STARTING/RUNNING/QUE_WAIT, so the
        oracle's DL-81 refusal does not block a restart, and this start is for the new run.
        The earlier attempt is stopped first, as an oracle kill, and keeps this start back
        until it settles; its stop closes the pipe. The vendor would run both. A task with no
        process of its own (a file watch) is cancelled, and nothing waits for it."""
        self._stop_earlier(job, run_number)
        # an update that stops keeps every job of its plan from starting (spec-reload)
        return self.update.holds(job) or self.blocked(job) is not None

    def _stop_earlier(self, job: str, run_number: int) -> None:
        """Before a dispatch of `job`'s current run, take the job's live task off `_live`, so
        the new one does not take its place unreaped: a task of an earlier run gets the oracle
        kill (`_kill`, DL-235); the task of the attempt a replacement replaces has ended, and
        is only reaped."""
        if spawn_superseded(self.oracle.store.job.get(job), run_number) is None:
            earlier = self._live.pop(job, None)
            if earlier is not None:
                self._kill(earlier)

    def _release(self, job: str) -> None:
        """Carry out the starts `job`'s unsettled attempts kept back, once nothing of the job
        blocks them (`blocked`), unless the engine drains (the restart launches those from
        their `dispatch_pending` records). Called whenever an attempt of the job settles, and
        by the update's application."""
        if self.update.holds(job):
            return  # the update's application releases it
        if self.draining or self.blocked(job) is not None:
            return
        starts = [item for item in self._held_starts if item.job == job]
        self._held_starts = [item for item in self._held_starts if item.job != job]
        # A start is held only by `_discharge`, which runs once the recovery's due work has run
        # (`_finish_recovery` or the live loop), so a released one is discharged at once (DL-425).
        for item in starts:
            self._discharge(item)

    def _forget_if_over(self, attempt: str) -> None:
        """An attempt whose plan is done and whose wrapper has exited can get no observation:
        the tier and the engine forget it."""
        facts = self._facts.get(attempt)
        if facts is None or not (facts.exited and facts.finished):
            return
        if self.attempts.knows(attempt):  # a quarantined file watch has no instance
            self.attempts.forget(attempt)
        del self._facts[attempt]
        self._restored.discard(attempt)
        if self._job_attempt.get(facts.job) == attempt:
            del self._job_attempt[facts.job]

    def attempt_view(self, job: str) -> dict[str, Any] | None:
        """The attempt `query` shows beside the job's status: its ordinal, its state, the cause
        of the stop or failing exit it replaced, the cause of the stop it takes and when that
        stop began (DL-426, DL-485, DL-576). An attempt of an earlier run than the row's that
        keeps the job's starts back (`blocked`) is shown with `held` whatever its state. Else
        None when the job's current run has no unsettled observed attempt."""
        row = self.oracle.store.job.get(job)
        blocking = self.blocked(job)
        held = (
            blocking is not None
            and row is not None
            and self._facts[blocking].run_number < row.run_number
        )
        attempt = blocking if held else self._job_attempt.get(job)
        if attempt is None or row is None:
            return None
        facts = self._facts[attempt]
        known = self.attempts.knows(attempt)
        # a quarantined file watch has its outcome committed and no instance
        state = self.attempts.state(attempt) if known else "ENDED"
        if not held and (facts.run_number != row.run_number or state not in UNSETTLED):
            return None
        view = {
            "run_id": attempt,
            "n": facts.ordinal,
            "state": state,
            "after": facts.after,
            "cause": self._stop_cause(attempt),
            "note": None,
            "since": facts.stop_began if state == "STOPPING" else None,
        }
        if held:
            view |= {"held": True, "note": STOP_IN_PROGRESS}
        return view

    def dispatch_wait(self, job: str) -> dict[str, Any] | None:
        """What keeps a start the oracle decided for `job`'s current run from its dispatch, or
        None when nothing is owed (`explain`, DL-534). It answers outside a restart's recovery
        only: until recovery ends, a start can be owed with no record of it yet (DL-102), so
        `explain` makes no dispatch claim then.

        The evidence is a held start for that job and run. One an unsettled attempt or an
        update's filter keeps back waits for the `drain` while the engine drains (the restart
        launches it), else for the `update` (its token, and whether its plan removes the job),
        else for the `cleanup` of the unsettled attempt of the job that blocks it. A plan's
        replacement waits for nothing live (DL-576). A `dispatch_pending` or a plan's dispatch
        step the store holds open while the engine drains waits for the `drain`. A run the oracle has moved past is discharged with no launch, so
        it owes none. The job's own running attempt is no evidence."""
        row = self.oracle.store.job.get(job)
        if row is None or spawn_superseded(row, row.run_number) is not None:
            return None
        run = row.run_number
        held = [item for item in self._held_starts if (item.job, item.run_number) == (job, run)]
        view: dict[str, Any] = {"run_number": run, "attempt": None, "token": None, "removes": False}
        if held:
            view["kind"] = held[0].owes
            if self.draining:
                return view | {"wait": "drain"}
            if self.update.holds(job):
                token, removes = self.update.token, self.update.removes(job)
                return view | {"wait": "update", "token": token, "removes": removes}
            return view | {"wait": "cleanup", "attempt": self.blocked(job)}
        if self.draining and self.journal is not None:
            carried = {item.pending for item in self._held_starts}
            table = self.journal.open
            stored = [
                "start"
                for seq, pending in table.pending.items()
                if (pending.job, pending.run_number) == (job, run) and seq not in carried
            ]
            stored += [
                "replacement"
                for attempt, plan in table.plans.items()
                if (plan.job, plan.run_number) == (job, run)
                and any(step["step"] == "dispatch" for step in plan.steps)
            ]
            if stored:
                return view | {"kind": stored[0], "wait": "drain"}
        return None

    def _init_live_state(self) -> None:
        """The queue and the live-run books `__init__` starts empty."""
        #: time-ordered input queue: (at, arrival seq, pending); provenance rides on
        #: Event.source (DL-68)
        self._queue: list[tuple[datetime, int, _Pending]] = []
        self._queue_seq = 0
        #: real-domain wake signal, set on every enqueue and adapter-task completion
        self._activity = asyncio.Event()
        self._live: dict[str, _LiveRun] = {}
        #: last run_number dispatched per job: the ghost-run gate. A resume seeds it from every
        #: row's run number (`runner_startup`), a bypassed run's included. In a live engine only
        #: a planned start advances it: an oracle-decided start, with its own numbered start
        #: entry; an injected CHANGE_STATUS STARTING writes none and, vendor parity, launches
        #: nothing (DL-550)
        self._dispatched: dict[str, int] = {}
        #: cancelled tasks awaiting collection; _settle re-raises any non-CancelledError they die
        #: with
        self._reaping: list[asyncio.Task[None]] = []
        #: task ids whose failure _settle has already raised: the corpse stays in
        #: `_live`/`_reaping` so a reversible catcher cannot consume the only
        #: observation, and teardown does not raise the same failure twice
        self._corpses_raised: set[int] = set()
        #: the dispatches startup owes (pending starts, plan replacements), and the journal's
        #: last instant. The loop carries them out once it has processed what is due at or
        #: before that instant or the clock, so the reconciliation inputs and the overdue timers
        #: apply first and a start they end is not launched (DL-102, DL-425)
        self._deferred: list[Deferred] = []
        self._deferred_after: datetime | None = None
        #: the starts a restart's replay derived whose run has not ended since, in the order
        #: derived (`Replay.unended`): every input the engine applies drops the runs it ends,
        #: and the restart's owed step reads what is left (DL-551)
        self.unended: dict[tuple[str, int], None] = {}
        #: killed tasks by id: their attempt is closed with a `stopped` outcome once reaped
        self._killed: dict[int, _LiveRun] = {}

    @property
    def machines(self) -> Executor:
        """This engine's one statechart executor (statechart-engine ss11)."""
        return self._machines

    @property
    def decisions(self) -> DecisionIndex:
        """The engine's decision index. One on another executor is refused, since it would split
        the process's one worklist (statechart-engine ss11)."""
        return self._decisions

    @decisions.setter
    def decisions(self, decisions: DecisionIndex) -> None:
        if decisions.machines is not self._machines:
            raise StatechartError(
                "admission: the decision index runs on another executor than the engine's"
                " (statechart-engine ss11)"
            )
        self._decisions = decisions

    def live_jobs(self) -> frozenset[str]:
        """Jobs with an in-flight adapter task; a filewatch is ONLY an in-flight task, so the ss10
        read model needs it (DL-78)."""
        return frozenset(self._live)

    def watching_interval(self, job: str) -> int | None:
        """The in-flight watch keeps its launch interval until restart (DL-469)."""
        live = self._live.get(job)
        return None if live is None else live.watch_interval_s

    def inject(
        self, ev: Event, *, source: EventSource | None = "control", request_id: str | None = None
    ) -> None:
        """Queue an external event (test scripts; ss10 sendevent verbs); it is never gated.

        Injected STATUS keeps its CHANGE_STATUS parity. source=None injects unattributed
        (oracle-direct scripts carry no provenance, DL-68). `request_id` makes the injection
        retryable: an exact retry under the same id is answered from its first decision and
        applies nothing (concurrency-model ss4 step 2). Omitted, the engine names the input.

        An event off its kind's payload schema raises `AdmissionRefused` here, and nothing is
        queued; the engine queues its own copy (`fresh_event`, DL-554)."""
        if ev.kind == "CLEAR_SCHEDULE_FAULT":
            raise AdmissionRefused(
                "CLEAR_SCHEDULE_FAULT requires the intended job revision", code="expect_required"
            )
        self._enqueue(fresh_event(ev), source=source, request_id=request_id)

    def submit(
        self, ev: Event, envelope: Envelope, *, source: EventSource = "control"
    ) -> Awaitable[ApplyResult]:
        """Queue one EXTERNALLY REQUESTED mutation and return its decision (concurrency-model
        ss0/ss4).

        The envelope carries the precondition, so this is the only entry point that satisfies
        ss0's mandate. The awaitable resolves when step 7 records the result, or raises
        `AdmissionRefused` if steps 1-2 refuse it. It never resolves before the decision exists:
        `command_committed` ("your envelope is durable") does not answer "did my kill land".
        An event off its kind's payload schema fails the awaitable at once with that refusal,
        and nothing is queued (`fresh_event`, DL-554)."""
        future: asyncio.Future[ApplyResult] = asyncio.get_running_loop().create_future()
        try:
            owned = fresh_event(ev)
            if owned.kind == "CLEAR_SCHEDULE_FAULT" and (
                source != "control" or f"job:{owned.payload['job']}" not in envelope.expect
            ):
                raise AdmissionRefused(
                    "CLEAR_SCHEDULE_FAULT requires the intended job revision",
                    code="expect_required",
                )
        except AdmissionRefused as exc:
            future.set_exception(exc)
            return future
        self._enqueue(
            owned,
            source=source,
            request_id=envelope.request_id,
            envelope=envelope,
            future=future,
        )
        return future

    def _enqueue(
        self,
        ev: Event,
        *,
        source: EventSource | None = "adapter",
        request_id: str | None = None,
        envelope: Envelope | None = None,
        future: asyncio.Future[ApplyResult] | None = None,
        step: tuple[str, int] | None = None,
    ) -> None:
        ev.source = source  # DL-68: the event carries its own provenance
        self._push(
            _Pending(
                at=ev.at,
                request_id=request_id,
                ev=ev,
                envelope=envelope,
                future=future,
                step=step,
            )
        )

    def _push(self, pending: _Pending) -> None:
        """Put one input on the time-ordered queue and wake the loop; the arrival counter keeps
        inputs stamped alike in raised order."""
        self._queue_seq += 1
        heapq.heappush(self._queue, (pending.at, self._queue_seq, pending))
        self._activity.set()

    def activate_schedules(
        self, at: datetime, resume: ScheduleResume, *, report_start: datetime | None = None
    ) -> None:
        self._schedule_report_start = report_start
        self._scheduled_resume = _Pending(
            at=at,
            request_id=None,
            source="scheduler",
            schedule=resume,
        )

    def _schedule_occurrences(self) -> Iterator[tuple[datetime, str, Occurrence]]:
        for name, row in self.oracle.store.job.items():
            if row.schedule is not None and (pending := row.schedule.pending) is not None:
                yield pending.due, name, pending

    def upcoming_schedule(self) -> list[tuple[datetime, str, Occurrence]]:
        return sorted(self._schedule_occurrences())

    def open_schedule_skips(self, job: str, at: datetime) -> int | None:
        """Read the current busy interval without changing its boundary or fault (DL-591)."""
        row = self.oracle.store.job.get(job)
        spec = self.oracle.store.schedule_specs.get(job)
        if row is None or row.status not in LIVE_OR_QUEUED or row.schedule is None or spec is None:
            return 0
        if row.schedule_halt is not None:
            return None
        try:
            return JobTimer(spec).count(
                row.schedule.boundary, at, inclusive=row.schedule.inclusive
            )[0]
        except JobTimerError:
            return None

    def _next_scheduled(self) -> tuple[datetime, str, Occurrence] | None:
        if self._scheduled_resume is not None or self.draining:
            return None
        return min(self._schedule_occurrences(), default=None)

    def _next_work(self, horizon: datetime, now: datetime) -> _Work:
        """Choose the loop's next act: one decision, five named outcomes (DL-137, DL-150; DL-145
        keeps the branch count).

        Three INDEPENDENT predicates over one observation decide it:

          E  a queued input is takeable: the queue head is at or before the horizon, no later
             than any timer, no later than any tick, and (real domain only) already due. The
             real domain compares the head with the timer's raw due instant (DL-232);
          S  a calendar tick is takeable: admission is not frozen, the tick is at or before the
             horizon, STRICTLY before the queue head, no later than any timer, and (real
             domain) already due;
          T  a timer firing is takeable: something is due, its effective instant is at or
             before the horizon, it is not held lazy by the frontier rule, and (real domain)
             already due. In the real domain a timer due strictly before a due queue head is
             also takeable. It fires as its own input, stamped at the latest of its due
             instant, the last admitted instant and the oracle's clock (ss0, DL-232).

        The priority order is E > S > T:

            E S T | choice
            ------+-----------------------------------
            0 0 0 | QUIESCE or WAIT (see below)
            0 0 1 | TIMER
            0 1 0 | TICK
            0 1 1 | TICK  (T masked by S)
            1 0 0 | EVENT
            1 0 1 | EVENT (T masked by E)
            1 1 0 | impossible
            1 1 1 | impossible

        E and S both require the other's instant to be non-None before comparing, so with both
        true the queue head and the tick both exist, and E asks `head_at <= sched_due` while S
        asks `sched_due < head_at`. A tick and a queued input stamped at the same instant are E's:
        the input feeds first and the tick waits one iteration.

        In the `0 0 0` row a virtual call or a non-service call at its finite horizon
        quiesces. Before a finite horizon, a real call may still wait for a live
        adapter or control input. An unbounded call with no known instant waits
        only for activity (DL-45).

        Commit discipline (DL-45): the real domain commits to work only once its instant is due;
        an earlier instant is waited out interruptibly, so a control injection or completion
        arriving mid-wait re-plans instead of feeding behind an already-journaled advance.
        Virtual jumps never yield."""
        if not self.clock.virtual:
            wall = now
            now = self.now_admitted(remember=False, wall=wall)
            horizon = max(horizon, now) if wall < now else now_of(horizon, self.frontiers.at)
        head_at = self._queue[0][0] if self._queue else None
        due = [
            t
            for t in (self.oracle.next_timer_due(), self.clock.next_sleeper_due())
            if t is not None
        ]
        raw_due = min(due) if due else None
        eff_due = max(raw_due, now) if raw_due is not None else None
        scheduled = self._next_scheduled()
        sched_due = None if scheduled is None else scheduled[0]
        # the instant a queued input must not pass: the effective due instant in the virtual
        # domain (the frontier rule), the raw one in the real domain (DL-232)
        head_gate = eff_due if self.clock.virtual else raw_due
        if (
            head_at is not None
            and head_at <= horizon
            and (head_gate is None or head_at <= head_gate)
            and (sched_due is None or head_at <= sched_due)
            and (self.clock.virtual or head_at <= now)
        ):
            return _Work(_Do.EVENT)
        if (
            sched_due is not None
            and sched_due <= horizon
            and (head_at is None or sched_due < head_at)
            and (eff_due is None or sched_due <= eff_due)
            and (self.clock.virtual or sched_due <= now)
        ):
            return _Work(_Do.TICK, at=sched_due)
        if (
            not self.clock.virtual
            and raw_due is not None
            and head_at is not None
            and raw_due < head_at
            and head_at <= horizon
            and head_at <= now
        ):
            # concurrency-model ss0 (DL-232): a timer due strictly before a due input fires as its
            # own input, so the revision it moves is one the input's gate reads. It is stamped at
            # the latest of its due instant, the last admitted instant and the oracle's clock
            floors = (self.frontiers.at, self.oracle._now)
            return _Work(_Do.TIMER, at=max([raw_due, *(t for t in floors if t is not None)]))
        if (
            raw_due is not None
            and eff_due is not None
            and eff_due <= horizon
            and (raw_due > now or horizon > now)
            and (self.clock.virtual or eff_due <= now)
        ):
            return _Work(_Do.TIMER, at=eff_due)
        # an observed attempt the oracle stopped is reaped once its wrapper records the end, and
        # that record and the plan it implies are still to come (spec-wiring 2b); a cancelled
        # task brings nothing more
        busy = bool(self._live) or any(id(task) in self._observed_tasks for task in self._reaping)
        finite = horizon != datetime.max
        if (
            self.clock.virtual
            or (finite and not self.hold_open and now >= horizon)
            or (
                not self.hold_open
                and not busy
                and not self._queue
                and raw_due is None
                and sched_due is None
            )
        ):
            return _Work(_Do.QUIESCE)
        target = min((t for t in (eff_due, head_at, sched_due) if t is not None), default=None)
        if target is not None and target > horizon:
            if not busy or now >= horizon:
                return _Work(_Do.QUIESCE)
            target = horizon
        elif target is None and finite and not self.hold_open:
            target = horizon
        return _Work(_Do.WAIT, at=target)

    async def run_until_quiescent(self, horizon: datetime) -> list[Event]:
        """Process every queued event, due oracle timer and adapter completion at or before
        `horizon`; return the oracle events emitted. Work due after the horizon stays pending
        for a later call (rehearse quiescence, ss9). Time only moves forward across calls.

        The frontier rule (bisimulation-pinned): a timer due at or before the already-processed
        instant (the frontier) fires only once the horizon lets time move PAST that instant, and
        then back-dated to its due time via advance(frontier), as oracle-direct feed() would fire
        it on the next event. Zero-delta deadlines (due == now at arming) stay lazy, and
        past-due timers do not trip advance()'s backwards-time check. `_next_work` makes the
        per-iteration choice.

        The zero-delay-cycle guard: a condition cycle over instant completions generates
        unbounded work at one frozen virtual instant (L010's concern at zero duration). The
        engine raises ZeroDelayCycleError after a catalog-scaled event budget at a single
        instant; the budget's floor is `INSTANT_BUDGET_FLOOR`.

        An exception out of the loop sets `failure` before it leaves, and a loop entered with
        `failure` set raises its cause at once (DL-563)."""
        return await self._latching(self._loop, horizon)

    async def _loop(self, horizon: datetime) -> list[Event]:
        """`run_until_quiescent`'s steps."""
        emitted: list[Event] = []
        instant: datetime | None = None
        instant_events = 0
        instant_budget = max(INSTANT_BUDGET_FLOOR, 100 * len(self.oracle.catalog.jobs))
        while True:
            cause = self.failure.cause
            if cause is not None:  # every entry and turn, before a stop's last records (DL-563)
                self._cause_raised = True
                raise cause
            if self.exit_code is not None and not self._answer_owed():
                self._finish_leaving()  # the lifecycle reached STOPPED (spec-drain)
                return emitted
            await self._settle()
            if (cause := self.failure.cause) is not None:
                # the settle may yield, and a latch set there ends the loop before it chooses
                # again, waits or returns (DL-563)
                self._cause_raised = True
                raise cause
            now = self.clock.now()
            if now != instant:
                instant, instant_events = now, 0
            ready_at = self.now_present(remember=False, wall=now)
            if not self.clock.virtual:
                self._note_clock_step(now, ready_at)
            resume_horizon = (
                max(horizon, ready_at) if not self.clock.virtual and now < ready_at else horizon
            )
            if (resume := self._scheduled_resume) is not None and resume.at <= resume_horizon:
                emitted.extend(await self._admit_and_apply(resume))
                self._scheduled_resume = None
            work = self._next_work(horizon, now)
            if (
                self.recovery is not None
                and not self._catch_up
                and not self._takes_due_work(work, max(ready_at, self._deferred_after or ready_at))
            ):
                # the barrier lifts once the catch-up's steps are taken and this pass has
                # processed every input, timer and tick due at or before the current instant, so
                # the recovered outcomes and the overdue deadlines apply first (spec-restart §6).
                # A due item the frontier rule holds lazy is not processed now and does not hold
                # it back. On the real clock a steady stream of due inputs delays it; it never
                # loses one
                self._finish_recovery()
                continue  # dispatch is not same-instant work: skip the budget
            if self._owed_work() is not None and work.do in (_Do.QUIESCE, _Do.WAIT):
                # nothing is due, so no admission is in progress: one owed step, with a turn for
                # every other task before and after it, so no ready task waits behind two steps
                # and an idle engine drains its backlog without spinning. An input that becomes
                # due during the first turn is applied after this one step (DL-543). A prune
                # step goes before a file step, never in the same turn (DL-557)
                await asyncio.sleep(0)
                # a report in that turn may have begun a stop drain or deferred a start
                owed = self._owed_work()
                if owed is not None:
                    owed()
                    await asyncio.sleep(0)
                continue  # a prune or file step is not same-instant work: skip the budget
            if work.do is _Do.EVENT:
                _, _, pending = heapq.heappop(self._queue)
                if pending.control is not None:
                    await self._control(pending)
                    continue  # a lifecycle step is not same-instant work: skip the budget
                out = await self._admit_and_apply(pending)
                emitted.extend(out)
                self._maybe_snapshot()
            elif work.do is _Do.TICK:
                selected = self._next_scheduled()
                assert selected is not None
                at, job, occurrence = selected
                assert work.at == at
                self._push(
                    _Pending(
                        at=at,
                        request_id=None,
                        ev=Event(at=at, kind="STARTJOB", payload={"job": job}, source="scheduler"),
                        schedule=ScheduleTick(
                            job=job,
                            occurrence=occurrence,
                            revision=self.oracle.store.job[job].state_rev,
                        ),
                    )
                )
            elif work.do is _Do.TIMER:
                assert work.at is not None
                # a time observation is an input (DL-44): its timer firings survive a crash, or
                # resume replay would resurrect a job the oracle killed. It is admitted like an
                # operator command, as an attempt with no verb (concurrency-model ss4)
                out = await self._admit_and_apply(_Pending(at=work.at, request_id=None))
                emitted.extend(out)
                self._maybe_snapshot()
            elif work.do is _Do.QUIESCE:
                # virtual: nothing can move without the clock; real: no work exists and none
                # can appear, or everything left is beyond the horizon (_next_work's `0 0 0` row)
                return emitted
            else:
                # real domain: block until queue activity or the instant _next_work chose; a
                # completed adapter task also fires _activity so _settle re-raises its failure
                self._activity.clear()
                await self.clock.wait_until(
                    work.at if work.at is not None else datetime.max, interrupt=self._activity
                )
                continue  # a pure wait is not same-instant work: skip the budget
            instant_events += 1
            if instant_events > instant_budget:
                assert instant is not None  # set the iteration `now` first moved
                started = sorted(
                    {
                        t.job
                        for t in self.oracle.trace()
                        if t.at == instant and t.transition.endswith("->STARTING")
                    }
                )
                raise ZeroDelayCycleError(
                    f"no virtual-time progress after {instant_events} events at "
                    f"{instant}: zero-delay condition cycle with instant completions? "
                    "(the AutoSys tight-loop pattern, L010; give the loop's jobs a "
                    "nonzero FakeAdapter duration or break the cycle)",
                    instant=instant,
                    jobs=tuple(started),
                )

    def _note_corpse(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._corpses_raised.add(id(task))

    async def _settle(self) -> None:
        """Yield until every live adapter task is done or parked on the clock and every cancelled
        task is reaped.

        Adapters block only via sleep_until, so a live task is either ready (one more yield lets
        it progress) or holds exactly one pending sleeper; live == pending means nothing can move
        without the clock. Reaped tasks that died with anything other than the cancellation
        re-raise here. Real domain (DL-43 item 5): adapters block on real IO, so settling makes
        one reaping pass with no spin, and the loop's activity event wakes it."""
        while True:
            for job, run in list(self._live.items()):
                if run.task.done():
                    # raise FIRST: a failed task stays in `_live`, so a reversible catcher cannot
                    # consume the only observation; the next settle re-raises the corpse, and the
                    # engine never resumes over a dispatched run whose task and completion are
                    # both gone
                    self._note_corpse(run.task)
                    _raise_if_failed(run.task)
                    del self._live[job]
                    self._task_done(run.task)
            still_reaping: list[asyncio.Task[None]] = []
            for task in self._reaping:
                if task.done():
                    self._note_corpse(task)
                    _raise_if_failed(task)
                    self._close_killed(task)
                    self._task_done(task)
                else:
                    still_reaping.append(task)
            self._reaping = still_reaping
            if not self.clock.virtual:
                return
            if not self._reaping and len(self._live) == self.clock.pending_sleepers():
                return
            await asyncio.sleep(0)

    async def _admit_and_apply(self, pending: _Pending) -> list[Event]:
        """The frozen admission order for ONE input (concurrency-model ss4); every input goes
        through it.

        Against ss4's numbered steps: framing and `baseline_id` are settled by construction (1);
        the index answers an exact retry before anything is stamped or appended, so a retry costs
        no index and moves no clock (2); the frontier checks the stamp is non-decreasing,
        `_dry_apply` may refuse a control input, `_dry_apply_engine_made` may quarantine an
        engine-made one or stop the engine, and only then does the frontier hand out the next
        index (3); the attempt is one record, so its time observation cannot be torn from its
        verb (4); the batch applies the time half, firing due timers, which puts a term_run_time
        kill AHEAD of the gate that reads the status it kills (5); the gate decides (6); the
        attempt and its result, with the revisions the input moved, are appended in one store
        transaction (4, 7), and only then is what it implies dispatched. Steps 5-7 do not yield.
        A plan step's done mark rides in the same transaction (spec-wiring 1b).

        A failed engine admits nothing: the latch's cause is raised here first (DL-563)."""
        if (cause := self.failure.cause) is not None:
            self._cause_raised = True
            raise cause
        ev = pending.ev
        envelope = pending.envelope
        fp = fingerprint(
            baseline_id=self.baseline_id,
            kind=ev.kind if ev is not None else None,
            payload=dict(ev.payload) if ev is not None else {},
            source=ev.source if ev is not None else pending.source,
            expect=envelope.expect if envelope is not None else None,
            claimed_actor=envelope.claimed_actor if envelope is not None else None,
        )
        if pending.request_id is not None:
            try:
                prior = self.decisions.lookup(pending.request_id, fp)
            except RequestCollision as exc:
                # a client error, not an engine one: refuse the request and keep serving
                self._refuse(pending, exc)
                return []
            if prior is not None:
                self.deduped.append((pending.request_id, prior))
                self._answer(pending, prior)
                return []  # a retry advances no logical time (CM-05)
        resume = pending.schedule if isinstance(pending.schedule, ScheduleResume) else None
        if not self.clock.virtual and resume is None:
            now = self.now_admitted(remember=False)
            pending = replace(
                pending, at=min(max(pending.at, self.frontiers.at or pending.at), now)
            )
        admitted = self.frontiers.admit(pending.at, resume=resume)
        # before the frontier moves: a refusal or a stop takes no index
        attempt = self._attempt(pending, admitted.committed_index, fp)
        quarantine: tuple[Rejection, Exception] | None = None
        forced: Rejection | None = None
        preflight: Applied | None = None
        if not attempt.engine_made and self.draining:
            # after `stop_requested`: the mutation is admitted, its time half applies, and its
            # decision records the refusal, so an exact retry is answered from it (spec-wiring 2b)
            forced = Rejection(
                "engine_draining", "the engine is draining: it takes no mutation until it restarts"
            )
        elif not attempt.engine_made:
            control = self._dry_apply(attempt)
            if isinstance(control, AdmissionRefused):
                self._refuse(pending, control)
                return []
            preflight = control
        elif attempt.schedule is None and _names_tombstone(self.oracle, attempt):
            # an engine-made input for a job an update removed: the oracle takes none for it
            forced = Rejection("stale_completion", "the job was removed by an update")
        else:
            dry = self._dry_apply_engine_made(attempt)
            if isinstance(dry, tuple):
                quarantine = dry
                forced = quarantine[0]
            else:
                preflight = dry
        if forced is not None:
            forced_trial = trial_apply(self.oracle, attempt, forced=forced)
            if isinstance(forced_trial, Exception):
                raise forced_trial
            preflight = forced_trial
        faults = () if preflight is None else preflight.result.schedule_faults
        prepared = None if preflight is None else preflight.prepared_start
        if self.clock.virtual:
            await self.clock.wait_until(pending.at)
        if self.journal is not None:
            self.journal.prove()  # an engine that lost the root applies nothing (S6b)
        if attempt.kind == "SEND_SIGNAL" and forced is None:
            # admitted against the attempt its line goes to, from here to the write without a
            # yield; a refusal takes no index (DL-586)
            refusal = self.stops.signal_refusal(str(attempt.payload["job"]))
            if refusal is not None:
                self._refuse(pending, refusal)
                return []
        # nothing moves before the wait: a cancel there leaves the engine as the store has it
        self.frontiers = admitted
        self.decisions.note(attempt)
        self._applying = True
        observations: list[StatusObservation] = []
        self.oracle.status_observations = observations if self.status_hooks is not None else None
        # the entries this input adds, its time half's included, commit with its record (DL-536)
        traced = self.oracle.trace_length()
        try:
            applied = apply_attempt(
                self.oracle,
                attempt,
                forced=forced,
                start_preflight=next((f for f in faults if f.site.operation == "start"), prepared),
                decisions=tuple(f for f in faults if f.site.operation == "decision"),
            )
        finally:
            self.oracle.status_observations = None
        # the index takes the decision before the store does, so a statechart error stops the
        # engine before any durable write of it (statechart-engine ss5)
        self.decisions.record(applied.result)
        selected = self._kill_signals(attempt, applied)
        step = pending.step
        if applied.clear_completed is not None:
            step = (applied.clear_completed, 0)
        superseded: tuple[str, ...] = ()
        if self.journal is not None:
            # the attempt and its decision are one transaction, durable before anything the
            # decision implies is dispatched or answered (ss7)
            also: list[Record] = []
            if step is not None:
                plan, position = step
                also.append(follow_up_done(plan, position, self.journal.next_seq(), pending.at))
            superseded = tuple(
                plan.attempt
                for plan in self.journal.open.plans.values()
                if plan.plan == "rerun" and (plan.job, plan.run_number) in applied.ended
            )
            also.extend(follow_up_done(plan, 0, None, pending.at) for plan in superseded)
            also.extend(self._accepted_stops(applied, selected, attempt))
            # a waiting start of a run this input ended is discharged with it (DL-551)
            retired = self.retire(applied.ended)
            also += [discharged_record(seq, pending.at) for seq in retired]
            entries = self.oracle.trace_since(traced)[1]
            # a run opened here is indexed under the rev the engine runs (DL-539)
            self.journal.admission(
                attempt,
                applied.result,
                *also,
                transitions=entries,
                rev=self.config_rev,
                stop_oracle=self.oracle,
            )
            self.unqueue(retired)
            if superseded:
                self._deferred = [item for item in self._deferred if item.plan not in superseded]
            if step is not None and step != pending.step:
                self._queue[:] = [item for item in self._queue if item[2].step != step]
                heapq.heapify(self._queue)
        for run in applied.ended:
            self.unended.pop(run, None)
        self.frontiers = self.frontiers.record(attempt.index, resume=resume)
        if resume is not None and not resume.genesis:
            from dsl41.start_refusals import missed_start_lines

            for line in missed_start_lines(
                self._schedule_report_start or resume.admission_floor,
                resume.floor,
                applied.result.schedule_settlements,
                self.oracle.store.job,
            ):
                best_effort_report(line)
        for fault in applied.result.schedule_faults:
            best_effort_report(fault.alert())
        if self.status_hooks is not None:
            try:
                self.status_hooks.delivery.observe(observations)
            except Exception:
                pass
        if quarantine is not None:  # loud once the quarantine is durable
            self.quarantined.append((applied.result, quarantine[1]))
            report_quarantine(applied.result)
        elif applied.result.decision == "rejected" and ev is not None:
            assert applied.result.reason is not None
            self.drops.append((ev, applied.result.reason))
        # the answer follows the durable decision and does not wait on its dispatch: a dispatch
        # that fails stops the engine with its own error, and never leaves the request unanswered
        self._answer(pending, applied.result)
        if attempt.kind == "SEND_SIGNAL" and applied.result.decision == "applied":
            # written once its decision is durable and before anything the input's time half
            # implies is dispatched, so it goes to the attempt it was admitted against (DL-586)
            self.stops.send_signal(str(attempt.payload["job"]), attempt.payload["signals"])
        self._dispatch(applied, selected)
        # every start the input decided has its `dispatch` or its `dispatch_pending` now
        self._applying = False
        if step is not None:
            self._step_done(step[0])
        for plan in superseded:
            self._step_done(plan)
        if applied.result.schedule_release is not None:
            job = applied.result.schedule_release.fault.site.job
            for owed in list(self._plans.values()):
                if owed.job == job and owed.steps and owed.steps[0]["step"] == "dispatch":
                    self.perform_plan(owed.attempt)
        return applied.emitted

    def _kill_signals(self, attempt: Attempt, applied: Applied) -> dict[int, tuple[int, ...]]:
        """DL-462: time-half kills use policy. Only a KILLJOB cascade takes its override."""
        default_signals = (self.profile or RuntimeProfile()).kill_signals
        override = default_signals
        if attempt.kind == "KILLJOB" and applied.result.decision == "applied":
            from dsl41.runtime_policy import RuntimePolicySettings

            override = RuntimePolicySettings.model_validate(
                {"kill_signals": attempt.payload.get("kill_signals", default_signals)}
            ).kill_signals
        return {
            index: override
            if applied.command_start is not None and index >= applied.command_start
            else default_signals
            for index in applied.kill_emissions
        }

    def _accepted_stops(
        self, applied: Applied, signals: Mapping[int, tuple[int, ...]], intent: Attempt
    ) -> list[Record]:
        """Record each first observed-attempt stop in its authorizing admission."""
        assert self.journal is not None
        plan, origins = self._effects(applied)
        records = []
        for kind, job, run in plan:
            if kind != "KILL":
                continue
            live = self._live[job]
            attempt = live.attempt
            if attempt is None or attempt not in self._facts:
                continue
            opened = self.journal.open.attempts.get(attempt)
            if opened is not None and opened.stop is None:
                records.append(
                    accepted_stop_record(
                        opened, signals.get(origins[kind, job, run]), intent.at, intent.index
                    )
                )
        return records

    def _dry_apply(self, attempt: Attempt) -> AdmissionRefused | Applied:
        """Apply a control input on a fork of the oracle; return why it must be refused, or None
        (concurrency-model ss4).

        The fork reaches the result the real apply will: `apply_attempt` reads nothing outside
        the oracle, and steps 5-7 do not yield to another writer. A gate rejection is not a
        refusal; the real apply decides and logs it. Every fault in either half refuses,
        unlogged. A payload the store cannot hold never gets here: the door refuses it
        (`fresh_event`, DL-554), and only an input through `inject` or `submit` is a control
        input."""
        named = attempt.payload.get("job")
        if isinstance(named, str) and named in self.oracle.store.tombstones:
            return AdmissionRefused(
                f"refused before admission: job {named!r} was removed by an update",
                code="unknown_job",
            )
        dry = trial_apply(self.oracle, attempt)
        if isinstance(dry, Exception):
            return AdmissionRefused(
                f"refused before admission: applying the input raised {type(dry).__name__}: {dry}",
                code="apply_faulted",
            )
        return dry

    def _dry_apply_engine_made(self, attempt: Attempt) -> Applied | tuple[Rejection, Exception]:
        """Apply an engine-made input on a fork of the oracle; return the rejection that
        quarantines it with the fault it met, or None to apply it as the gate decides
        (concurrency-model ss4).

        A fault does not refuse, since nobody would hear of it. If the time half applies alone on
        a second fork, the input is logged with a rejected `engine_apply_faulted` decision and
        its time half applies. If the time half raises too, the engine stops before the frontier
        moves and before the append, with `TimeHalfStop`.

        The fault is kept without its traceback, whose frames hold the fork."""
        try:
            quarantine = classify_fault(self.oracle, attempt)
        except TimeHalfFault as stop:
            raise TimeHalfStop(attempt, stop.cause, stop.full) from stop.cause
        if not isinstance(quarantine, tuple):
            return quarantine
        rejection, fault = quarantine
        return rejection, _without_frames(fault)

    def _dispatchable(self) -> frozenset[str]:
        """Jobs this engine has a dispatch row for: a catalog entry whose job_type has a
        registered adapter. Boxes and pseudo-entries are never an effect."""
        return frozenset(
            name
            for name, job_ir in self.oracle.catalog.jobs.items()
            if job_ir.job_type in self.adapters
        )

    @staticmethod
    def _answer(pending: _Pending, result: ApplyResult) -> None:
        if pending.future is not None and not pending.future.done():
            pending.future.set_result(result)

    def _refuse(self, pending: _Pending, exc: AdmissionRefused) -> None:
        """Steps 1-2's other outcome: answer the refusal and record it on `refused_inputs`, since
        a refusal leaves NOTHING in the log (no index, no record)."""
        self.refused_inputs.append((pending.ev, exc))
        if pending.future is not None and not pending.future.done():
            pending.future.set_exception(exc)

    def _attempt(self, pending: _Pending, index: int, fp: str) -> Attempt:
        ev = pending.ev
        envelope = pending.envelope
        return Attempt(
            index=index,
            at=pending.at,
            request_id=pending.request_id or f"{ENGINE_REQUEST_ID_PREFIX}{index}",
            fingerprint=fp,
            kind=ev.kind if ev is not None else None,
            payload=dict(ev.payload) if ev is not None else {},
            source=ev.source if ev is not None else pending.source,
            expect=dict(envelope.expect) if envelope is not None else None,
            schedule=pending.schedule,
            protected_runs=self._protected_runs(),
            clear_terminal=self._terminal_for_clear(ev),
            terminal_step=self._terminal_step(pending.step),
            claimed_actor=envelope.claimed_actor if envelope is not None else None,
        )

    def _protected_runs(self) -> tuple[ProtectedRun, ...]:
        if self.journal is None:
            return ()
        return tuple(
            fact
            for fact in self.journal.open.protected_runs()
            if fact.phase == "terminal"
            or fact.stop_cause is not None
            or (
                self.attempts.knows(fact.attempt)
                and self.attempts.state(fact.attempt) == "STOPPING"
            )
        )

    def _terminal_for_clear(self, ev: Event | None) -> OwedTerminal | None:
        if ev is None or ev.kind != "CLEAR_SCHEDULE_FAULT" or self.journal is None:
            return None
        job = str(ev.payload["job"])
        row = self.oracle.store.job.get(job)
        if row is None or row.schedule_halt is None:
            return None
        return self.journal.open.terminal_for(job, row.run_number)

    def _terminal_step(self, step: tuple[str, int] | None) -> OwedTerminal | None:
        if step is None or self.journal is None:
            return None
        plan = self.journal.open.plans[step[0]]
        return plan.terminal() if plan.stop_cause is not None else None

    def _dispatch(
        self, applied: Applied, selected: Mapping[int, tuple[int, ...]] | None = None
    ) -> None:
        """Carry out what one decided input implies, in the order its events were emitted
        (`dispatch_plan`, ss4). This is the only place a decided start or kill is acted on.

        Only a start the input decided and did not end is started (`Applied.starts`, DL-551). A
        planned start counts as dispatched for the ghost-run gate whether or not it launches
        (DL-234), so a STARTING overwrite at the same run number plans no second one. A kill
        cancels the live task of the run it names. That run is the job's live run when the plan
        is made, and nothing earlier in the plan replaces it: a kill is planned once per job, and
        a start of the job ahead of its kill would be a start the input then ended, which is not
        planned (DL-551)."""
        plan, origins = self._effects(applied)
        for kind, job, run_number in plan:
            if kind == "SPAWN":
                self._dispatched[job] = max(self._dispatched.get(job, 0), run_number)
                if self.recovery is not None:
                    self._owe(job, run_number)
                elif self.draining:
                    self._pending(job, run_number)  # launched by the restart (spec-drain)
                elif self._must_wait(job, run_number):
                    # held behind its job's unsettled attempt until that settles (DL-426)
                    self._held_starts.append(
                        Deferred(job, run_number, pending=self._pending(job, run_number))
                    )
                else:
                    self.spawn(job, run_number)
                continue
            live = self._live.pop(job)
            self._kill(live, (selected or {}).get(origins[(kind, job, run_number)]))

    def _effects(
        self, applied: Applied
    ) -> tuple[list[tuple[DispatchKind, str, int]], dict[tuple[DispatchKind, str, int], int]]:
        origins: dict[tuple[DispatchKind, str, int], int] = {}
        plan = dispatch_plan(
            applied.emitted,
            dispatched=self._dispatched,
            live={job: run.run_number for job, run in self._live.items()},
            dispatchable=self._dispatchable(),
            starts=applied.starts,
            origins=origins,
        )
        return plan, origins

    def _kill(self, live: _LiveRun, signals: tuple[int, ...] | None = None) -> None:
        """Stop a live attempt the oracle ended. An observed attempt gets `stop` with cause
        `oracle_kill` (one ended already gets nothing): a KILLJOB's `signals` go to its wrapper
        as its `kill` line, and a stop without them closes the pipe (DL-462, DL-576). Its task
        is reaped once the wrapper has recorded the end. Any other task is cancelled, and once
        it is reaped its attempt is closed with a `stopped` outcome and no plan: the oracle
        decided the run's end (spec-wiring 2b's interruption rule, step 3)."""
        self._reaping.append(live.task)
        if live.attempt in self._facts:
            if self.attempts.state(live.attempt) in {"SPAWNING", "RUNNING"}:
                self._facts[live.attempt].kill_signals = signals
            if self.attempts.state(live.attempt) in UNSETTLED:
                self.attempts.stop(live.attempt, ORACLE_KILL)
            return
        live.task.cancel()
        self._killed[id(live.task)] = live

    def _close_killed(self, task: asyncio.Task[None]) -> None:
        live = self._killed.pop(id(task), None)
        if live is None or live.attempt is None or self.journal is None:
            return
        # Nothing suspends between the end of the settling pass and dispatch of the same
        # input; held starts cancel their predecessor, and a watch's outcome write and
        # completion do not suspend (DL-491).
        assert live.attempt in self.journal.open.attempts, "a cancelled attempt is still open"
        job = self.journal.open.attempts[live.attempt].job
        at = self.now_present()
        self.journal.append(
            outcome_record(live.attempt, job, live.run_number, "stopped", {}, at, cause="killed"),
            plan_record(live.attempt, job, live.run_number, "none", [], at),
        )

    def _owe(self, job: str, run_number: int) -> None:
        """A start decided while the engine recovers (a dependent of a recovered completion):
        durable at once as `dispatch_pending`, and launched only once the due work has run, so a
        deadline already past ends it first (DL-425)."""
        assert self.journal is not None  # only a restart recovers, and it holds the store
        at = self.now_present()
        row = self.oracle.store.job.get(job)
        scheduled = row.status_at if row is not None and row.status_at is not None else at
        seq = self.journal.append(pending_record(job, run_number, scheduled, at))
        self.defer(Deferred(job, run_number, pending=seq), after=self._deferred_after or at)

    def _pending(self, job: str, run_number: int) -> int:
        """A start this engine does not launch now, durable as `dispatch_pending`: one decided
        while the engine drains (the restart's owed step launches it, spec-drain), or one an
        unsettled attempt of its job keeps back (DL-426). Answers the record's seq."""
        # Drains and held starts require a journal; play_once has neither (spec-drain).
        assert self.journal is not None
        at = self.now_present()
        row = self.oracle.store.job.get(job)
        scheduled = row.status_at if row is not None and row.status_at is not None else at
        return self.journal.append(pending_record(job, run_number, scheduled, at))

    def retire(self, ended: Collection[tuple[str, int]]) -> list[int]:
        """The seqs of the open `dispatch_pending` records whose start is no longer wanted: a
        start of a run in `ended`, or of an earlier run of its job. A start the engine decided
        is wanted until its run ends (DL-551); its discharge commits with the record that ends
        the run."""
        assert self.journal is not None  # a pending record is the store's
        last = {job: run for job, run in sorted(ended)}
        return [
            seq
            for seq, pending in sorted(self.journal.open.pending.items())
            if pending.run_number <= last.get(pending.job, 0)
        ]

    def unqueue(self, pendings: Collection[int]) -> None:
        """Take the queued copies of the discharged `dispatch_pending` records `pendings` off the
        held and the deferred starts, so no release launches them (DL-551)."""
        self._held_starts = [item for item in self._held_starts if item.pending not in pendings]
        self._deferred = [item for item in self._deferred if item.pending not in pendings]

    def _finish_recovery(self) -> None:
        """Lift the restart's barrier: carry out the dispatches the catch-up owes, each removed
        only once its `dispatch` (or its discharge) has committed, so one that raises leaves
        itself and the rest owed; then record the start (`recovery`) and mark the engine started
        (spec-restart §6, item 4)."""
        while self._deferred:
            self._discharge(self._deferred[0])
            self._deferred.pop(0)
        recovery, self.recovery = self.recovery, None
        assert recovery is not None  # the loop finishes only a recovery in progress
        self.lifecycle.replay_done()  # the lifecycle leaves STARTING at the barrier
        recovery()
        self.started.set()

    def defer(self, item: Deferred, *, after: datetime) -> None:
        """Queue a dispatch a recovering engine owes for the loop (`Deferred`).

        `after` is the barrier's watermark: the loop carries the item out once it has processed
        what is due at or before the later of that instant and the clock, so the restart's
        reconciliation and every overdue timer apply first.

        A pending start is admitted once: a call for a `dispatch_pending` record that a queued or
        held item already carries changes nothing, so a start the catch-up owed and queued is not
        queued again by the owed step (DL-425, DL-426)."""
        if item.pending is not None and any(
            queued.pending == item.pending for queued in (*self._deferred, *self._held_starts)
        ):
            return
        if item.plan is not None and item in self._deferred:
            return
        self._deferred.append(item)
        self._deferred_after = max(after, self._deferred_after or after)

    def _discharge(self, item: Deferred) -> None:
        """Carry out one owed dispatch, or record why it is not carried out: a run the oracle
        has moved past is not launched (DL-232), and its pending record or plan step is closed
        with no launch (spec-wiring 1b, spec-restart §6). A plan's dispatch is the plan's
        last step, so the plan is then done."""
        row = self.oracle.store.job.get(item.job)
        superseded = spawn_superseded(row, item.run_number)
        wall = self.clock.now()
        if item.plan is None:  # a start, pending in the store when the engine has one
            if superseded is not None:
                # Every plan-less deferred start carries its durable pending record (DL-491).
                assert item.pending is not None, "an owed start has a pending record"
                assert self.journal is not None  # a pending record is the store's
                self.journal.append(discharged_record(item.pending, self.now_present(wall=wall)))
                return
            if self._must_wait(item.job, item.run_number):
                self._held_starts.append(item)  # until its job's attempt settles (DL-426)
                return
            self._dispatched[item.job] = max(self._dispatched.get(item.job, 0), item.run_number)
            self.spawn(item.job, item.run_number, discharges=item.pending)
            return
        assert item.attempt is not None  # a plan's replacement names its attempt
        if superseded is None and row is not None and row.schedule_halt is not None:
            return  # the exact plan remains open until release or a logical end
        if superseded is not None or item.job not in self._dispatchable():
            # Plans come from commit_outcome or perform_owed_plans, both journaled (DL-426).
            assert self.journal is not None
            self.journal.append(
                follow_up_done(item.plan, item.step, None, self.now_present(wall=wall))
            )
        else:
            # a replacement waits for nothing: its job's one unsettled attempt is the one it
            # replaces. The filter holds only while an attempt the update stops is unsettled,
            # and that outcome, so its plan, commits after the application. A restart's
            # catch-up ends every open attempt before any request, so an update admitted
            # before its barrier has nothing to wait for and applies at once (DL-527, DL-576)
            self._stop_earlier(item.job, item.run_number)
            self.spawn(
                item.job,
                item.run_number,
                attempt=item.attempt,
                ordinal=item.ordinal,
                env=item.env,
                step=(item.plan, item.step),
                after=item.after,
            )
        self._step_done(item.plan)

    def _takes_due_work(self, work: _Work, instant: datetime) -> bool:
        """Whether the loop's chosen act processes an input, a timer or a tick due at or before
        `instant`."""
        if work.do is _Do.EVENT:
            return self._queue[0][0] <= instant
        if work.do in (_Do.TICK, _Do.TIMER):
            assert work.at is not None
            return work.at <= instant
        return False

    def spool_of(self, job_ir: JobIR, run_number: int, ordinal: int) -> Path | None:
        """Where an attempt's spool lives: a command attempt has its own directory under its
        run's, so a replacement never meets the first one's exclusive `mkdir`. A file watch's
        first attempt keeps its run directory and `watch.jsonl` as its identity (spec-wiring
        2b); a later one, which an update made, has its ordinal's directory and its own log
        (DL-566)."""
        if self.run_root is None:
            return None
        run_dir = self.run_root / "runs" / f"{job_ir.name}.{run_number}"
        return run_dir if job_ir.job_type == "FW" and ordinal == 1 else run_dir / str(ordinal)

    def spawn(
        self,
        job: str,
        run_number: int,
        *,
        attempt: str | None = None,
        ordinal: int = 1,
        env: Mapping[str, str] | None = None,
        discharges: int | None = None,
        step: tuple[str, int] | None = None,
        after: str | None = None,
    ) -> bool:
        """Start run `run_number` of `job` unless the oracle has moved past it; True if it was
        started. The `dispatch` record, with the attempt's freshly minted id, is durable before
        the adapter task exists (journal before effect, ss7; DL-118). `attempt`, `ordinal`,
        `env` and `after` name a replacement attempt a plan chose; `discharges` a pending start
        this dispatch ends; `step` the plan step whose done mark rides with the record.

        An observed adapter's attempt gets its `ATTEMPT` instance first, keyed by its run id, so
        the tier knows it before anything spawns (spec-wiring 2b)."""
        if spawn_superseded(self.oracle.store.job.get(job), run_number) is not None:
            return False  # the batch ended the run, or another start overtook it (DL-232)
        job_ir = self.oracle.catalog.jobs[job]  # `_dispatchable` holds catalog jobs only
        adapter = self.adapters[job_ir.job_type]
        run_id = attempt or str(uuid.uuid4())
        spool = self.spool_of(job_ir, run_number, ordinal)
        wall = self.clock.now()
        now = self.now_present(remember=False, wall=wall)
        row = self.oracle.store.job.get(job)
        scheduled = row.status_at if row is not None and row.status_at is not None else now
        # the invocation the process is given is the one the record holds (crash spec)
        invocation = invocation_env(job, run_number, scheduled, ordinal)
        if env is not None:
            invocation["DSL41_SCHEDULED_AT"] = env["DSL41_SCHEDULED_AT"]
        previous = self.dispatches.get(job, {})
        if ordinal > 1 and previous:
            check_dispatch(previous)
        if ordinal > 1 and (
            previous.get("run_number") != run_number or "first_dispatch_seq" not in previous
        ):
            raise EngineError("version-28 replacement lacks its first dispatch sequence (DL-447)")
        first_seq = (
            previous["first_dispatch_seq"]
            if previous.get("run_number") == run_number and "first_dispatch_seq" in previous
            else self.journal.next_seq()
            if self.journal is not None
            else self._dispatch_seq + 1
        )
        overlay = dict(self.profile.job_env if self.profile is not None else {})
        invocation = {
            **overlay,
            **invocation,
            "AUTO_JOB_NAME": job,
            "AUTORUN": f"{first_seq}-{ordinal}",
            "DSL41_RUN": invocation_tag(run_id, job, run_number, self.boot_id),
        }
        if self.control_socket is not None:
            invocation["DSL41_SOCKET"] = str(self.control_socket)
        if isinstance(adapter, ObservedAdapter):
            invocation[COOKIE_ENV] = cookie(self.root_id, run_id)
        inherited = inherited_environment(self.startup_env)
        defaults = {}
        if self.run_root is not None:
            out, err = job_log_paths(job_ir, run_number, self.run_root)
            defaults = {
                "std_out_file": out,
                "std_err_file": err,
            }
        cwd = self.startup_cwd
        try:
            paths, referenced = (
                ({}, set())
                if self.clock.virtual
                else resolve_streams(
                    job_ir, {**inherited, **invocation}, cwd=cwd, defaults=defaults
                )
            )
        except RuntimeVariableError as exc:
            raise EngineError(f"preflight ERROR [runtime-variable]: {exc}") from exc
        except PolicyRefused as exc:
            finding = exc.finding
            raise EngineError(f"preflight ERROR [{finding.code}]: {finding.message}") from exc
        referenced_inherited = {
            name: inherited[name] for name in referenced if name not in invocation
        }
        held = self.evidence.get(job)
        if held is not None and held["run_number"] != run_number:
            del self.evidence[job]  # the evidence stays until the job's next start (spec-crash)
        observed = isinstance(adapter, ObservedAdapter)
        if observed:
            # wire_from_profile wires observed adapters only on stored runs (spec-wiring 2b).
            assert spool is not None, "command dispatch needs a run_root (real domain only)"
            # the command and its children carry the attempt's marker (DL-580)
            invocation[COOKIE_ENV] = cookie(self.root_id, run_id)
            self.attempts.dispatch(run_id)
            self._facts[run_id] = AttemptFacts(
                run_id, job, run_number, ordinal, spool, invocation, after
            )
            self._job_attempt[job] = run_id
        if self.journal is not None:
            now = self.now_present(wall=wall)
            records = [
                dispatch_record(
                    job,
                    run_number,
                    attempt=run_id,
                    spool=None if spool is None else str(spool),
                    started_at=now,
                    rev=self.config_rev,
                    ordinal=ordinal,
                    env=invocation,
                    discharges=discharges,
                    after=after,
                    first_dispatch_seq=first_seq,
                    inherited=referenced_inherited,
                    paths=paths,
                    cwd=str(cwd),
                )
            ]
            if step is not None:
                records.append(follow_up_done(step[0], step[1], self.journal.next_seq(), now))
            self.journal.append(*records)
        else:
            self._dispatch_seq += 1
            self.dispatches[job] = {
                "run_number": run_number,
                "first_dispatch_seq": first_seq,
                "env": invocation,
                "paths": paths,
            }
        self._launch(
            job_ir,
            run_number,
            adapter,
            run_id=run_id,
            spool=spool,
            env=invocation,
            observed=observed,
            ordinal=ordinal,
        )
        return True

    def _launch(
        self,
        job_ir: JobIR,
        run_number: int,
        adapter: JobAdapter,
        *,
        run_id: str | None = None,
        spool: Path | None = None,
        env: Mapping[str, str] | None = None,
        observed: bool = False,
        ordinal: int = 1,
    ) -> None:
        """Create the adapter task, from `spawn` and from a restart's FW re-dispatch, an
        idempotent re-read under the run's recorded `run_id`. None lets the adapter mint its
        own. `env` is the invocation the process is given, `ordinal` the attempt's in its run.
        An `observed` attempt's adapter reports to the attempt tier instead of completing the
        run itself."""
        loop = asyncio.get_running_loop()
        if observed:
            assert run_id is not None and isinstance(adapter, ObservedAdapter)
            launch = self._facts[run_id].launch = Launch(Observer(self.stops, run_id), spool)
            profile = self.profile or RuntimeProfile()
            ctx = AdapterContext(
                clock=self.clock,
                run_root=self.run_root,
                run_id=run_id,
                fence=self.fence,
                spool=spool,
                env=dict(env or {}),
                paths=self.dispatches.get(job_ir.name, {}).get("paths"),
                startup_env=self.startup_env,
                shell=resolve_job_shell(profile.job_shell),
                site_profile=profile.job_profile,
                std_file_mode=profile.std_file_mode,
                job_exec=profile.job_exec,
            )
            task = loop.create_task(
                self._latching(adapter.observe, job_ir, run_number, ctx, launch)
            )
            self._observed_tasks[id(task)] = run_id
        else:
            task = loop.create_task(
                self._latching(
                    self._run_adapter,
                    job_ir,
                    run_number,
                    adapter,
                    run_id,
                    spool,
                    dict(env or {}),
                    ordinal,
                )
            )
        task.add_done_callback(lambda _t: self._activity.set())
        interval = None
        if isinstance(adapter, FileWatcherAdapter) and isinstance(job_ir.exec_, FwSpec):
            interval = job_ir.exec_.watch_interval or adapter.default_interval_s
        self._live[job_ir.name] = _LiveRun(
            run_number=run_number, task=task, attempt=run_id, watch_interval_s=interval
        )

    async def shutdown(self) -> None:
        """Cancel every live adapter task and collect the cancellations, re-raising anything a
        task died with OTHER than the cancellation. An engine that had failed before its shutdown
        raises nothing: a task's fault goes to the latch, and a cause no loop turn raised is
        reported on standard error (DL-563). This is the orderly harness and rehearse teardown; the wrapper records the outcome of a tethered kill (ss6a), and the next start
        settles the attempt from that record.

        Anyone parked on a decision is told first (S3) that their input never reached admission,
        so nothing in the log refers to it."""
        # a task's fault is raised as before unless the engine had failed before its teardown
        failed = self.failure.is_set
        if self.status_hooks is not None:
            await self.status_hooks.close()
        for _, _, pending in self._queue:
            if pending.reply is not None and not pending.reply.done():
                # a stop queued behind the one that stopped the engine: it is answered too
                pending.reply.set_result(self.lifecycle.state)
            if pending.future is not None and not pending.future.done():
                pending.future.set_exception(
                    AdmissionRefused(
                        "engine shut down before this input was admitted",
                        code="engine_shutting_down",
                    )
                )
        tasks = [run.task for run in self._live.values()] + self._reaping
        self._live.clear()
        self._reaping = []
        self._killed.clear()
        self.stops.cancel_all()
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_archive()
        await self._stop_retention()
        for task, result in zip(tasks, results, strict=True):
            if id(task) in self._corpses_raised:
                continue  # _settle already raised this failure to a caller
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                if failed and isinstance(result, Exception):
                    # a failed engine's shutdown raises nothing: the latch keeps the first
                    # cause and the gravest, and reports a later fault (DL-563)
                    self.failure.set(result)
                    continue
                raise result
        if self.failure.cause is not None and not self._cause_raised:
            # no loop turn raised it: a cancelled loop, or one that had ended (DL-563)
            best_effort_report(f"dsl41: the engine failed: {self.failure.cause!r}")

    async def _stop_archive(self) -> None:
        """Stop the archive worker and wait for it within `STOP_DEADLINE_S` (DL-545). Every
        report after this is of an older round and owes nothing. A worker that outlives the
        deadline is left: it stops after its batch, and a batch only adds copies to the
        archive, so no live row is deleted on its word."""
        self._archive_round += 1
        worker = self.archive
        if worker is None:
            return
        worker.stop()
        if not await asyncio.to_thread(worker.join, STOP_DEADLINE_S):
            best_effort_report(
                f"dsl41: WARNING: {worker.path}: the archive worker did not stop within"
                f" {STOP_DEADLINE_S}s; the shutdown goes on without it (DL-545)"
            )

    async def _run_adapter(
        self,
        job_ir: JobIR,
        run_number: int,
        adapter: JobAdapter,
        run_id: str | None = None,
        spool: Path | None = None,
        env: dict[str, str] | None = None,
        ordinal: int = 1,
    ) -> None:
        ctx = AdapterContext(
            clock=self.clock,
            run_root=self.run_root,
            run_id=run_id,
            fence=self.fence,
            spool=spool,
            env=env or {},
            ordinal=ordinal,
        )
        result = await adapter.run(job_ir, run_number, ctx)
        # (job, run_number) ride along for the ss4 stale-completion gate
        payload: dict[str, object] = {"job": job_ir.name, "run_number": run_number}
        payload |= status_payload(result, where=f"adapter for {job_ir.name!r}")
        at = self.now_present()
        try:
            # an adapter's result is a fresh event: it fits the schema before it is recorded,
            # or the engine stops, as on a result it cannot read (DL-554)
            completion = fresh_event(Event(at=at, kind="STATUS", payload=payload))
        except AdmissionRefused as exc:
            raise EngineError(f"adapter for {job_ir.name!r} returned {result!r}: {exc}") from exc
        payload = completion.payload
        step: tuple[str, int] | None = None
        if self.journal is not None and run_id is not None:
            # the attempt's end and its plan, one transaction: the completion is the plan's one
            # step, marked done with the admission that feeds it (spec-wiring 1b)
            self.journal.append(
                outcome_record(run_id, job_ir.name, run_number, outcome_kind(result), payload, at),
                plan_record(run_id, job_ir.name, run_number, "complete", [feed_step(payload)], at),
            )
            step = (run_id, 0)
        # source="adapter" makes this a COMPLETION, subject to the ss4 stale gate
        # (runner_admission)
        self._enqueue(completion, step=step)

    # ---- snapshots (spec-wiring 1b)

    @property
    def at_applied_boundary(self) -> bool:
        """Whether a snapshot may be taken now: every applied input is recorded with the
        `dispatch` of each start it decided, and the engine is not recovering (no snapshot
        during startup, spec-wiring 1b)."""
        return not self._applying and self.recovery is None and not self._deferred

    def _maybe_snapshot(self) -> None:
        """Take a snapshot when `snapshot_interval_s` has passed since the last one and the
        journal moved, once the dispatches startup owes are done. Called after a batch has been
        applied and dispatched: a fully applied boundary."""
        if self.settings is None or self.journal is None or not self.at_applied_boundary:
            return
        if self.draining:
            return  # the drain ends in its own snapshot; the restart must see `draining`
        now = self.clock.now()
        if self._snapshot_at is None:
            self._snapshot_at = now
            return
        interval = timedelta(seconds=self.settings.snapshot_interval_s)
        if now - self._snapshot_at >= interval and self.journal.last_seq > self._snapshot_seq:
            self.take_snapshot()

    def _owed_step(self) -> int | None:
        """The bound of the prune step the loop owes and may take now: at an applied boundary,
        not recovering and not in the stop drain (DL-543)."""
        if self._prune_owed is None or not self.at_applied_boundary or self.draining:
            return None
        return self._prune_owed

    def _owed_work(self) -> Callable[[], None] | None:
        """The owed step the loop may take now: a prune step first, else a file step; never
        both in one turn (DL-543, DL-557)."""
        bound = self._owed_step()
        if bound is not None:
            return lambda: self._prune_step(bound)
        return self._retention_step if self._owed_files() else None

    def take_snapshot(self) -> int:
        """Snapshot the engine at the journal's last seq, then prune behind it (spec-wiring 1b):
        every snapshot but the latest two goes, then one step of at most `PRUNE_STEP` rows
        below `min(snapshot seq, the oldest seq the open table refers to)` and older than
        `retention_days`; a longer backlog is owed to the loop, which takes it a step at a time
        when nothing else is due (DL-543). With an archive worker the round takes no step: it
        asks the worker to verify copies below the bound, and the worker's reports owe the steps
        (DL-545). Answers the snapshot's seq."""
        assert self.journal is not None
        journal = self.journal
        journal.prove()  # an engine that lost the root writes no snapshot (S6b)
        seq = journal.last_seq
        wall = self.clock.now()
        now = self.now_present(remember=False, wall=wall)
        retention = None if self.settings is None else self.settings.retention_days
        runs = run_history(
            self.restored_runs,
            self.oracle.trace(),
            None if retention is None else now - timedelta(days=retention),
            self.restored_rows,
            # an engine built bare (no restart, no genesis) runs one rev from its start
            self.config_rev if self.trace_rev is None else self.trace_rev,
        )
        # a failed store write fails the engine (DL-563), and so does a snapshot its own start
        # would refuse: its bytes are read back as the restart reads them, and not written
        # (DL-585)
        where = "the snapshot this engine writes"
        with journal.writing():
            data = encode_snapshot(
                self.oracle,
                frontiers=self.frontiers,
                position=journal.position,
                config_rev=self.config_rev,
                open_table=journal.open,
                evidence=self.evidence,
                runs=runs,
            )
            read = decode_snapshot(seq, data, where=where, remedy=UNWRITTEN_REMEDY)
            if read.position.last_at is None:
                # the start refuses a snapshot whose marker alone follows it with no instant
                fault = ValueError("null last_at")
                what = f"snapshot at seq {seq}"
                raise StoredStateRefused(where, what, fault, remedy=UNWRITTEN_REMEDY)
            journal.store.put_snapshot(seq, STATE_MACHINE_VERSION, data)
        now = self.now_present(wall=wall)
        journal.engine("snapshot", now, seq=seq)
        self._snapshot_at = wall
        self._snapshot_seq = seq
        if self.settings is not None:
            # the cleanup commits on its own, so a step that raises leaves it done (DL-543)
            with journal.writing():
                journal.store.prune_snapshots()
            floor = min(seq, journal.open.floor() or seq)
            cutoff = now - timedelta(days=self.settings.retention_days)
            bound = journal.store.prune_bound(floor, cutoff)
            assert bound is not None  # the snapshot above is stored
            if self.archive is None:
                self._prune_step(bound)
            elif not self.draining:
                # DL-545: the worker copies and verifies below the bound first; only its
                # reports owe steps. The stop's own snapshot asks for no round
                self._archive_round += 1
                self._archive_bound = bound
                self.archive.request(self._archive_round, bound)
            self._retention_round(wall)
        return seq

    def _prune_step(self, bound: int) -> None:
        """One prune step of at most `PRUNE_STEP` journal rows below `bound`, once the run
        root's lock is proved (S6b); pruning stays owed while rows below it remain (DL-543)."""
        assert self.journal is not None
        self.journal.prove()  # an engine that lost the root deletes nothing (S6b)
        store = self.journal.store
        self._prune_owed = None
        with self.journal.writing():  # a failed store write fails the engine (DL-563)
            pruned = store.prune_step(bound, PRUNE_STEP)
        if pruned.decision is not None:
            # a pruned request id is free again: retention is the one authority for retry and
            # reuse, before and after a restart (spec-journal). Decisions go in index order, so
            # every decision up to the step's highest went with it (DL-543)
            self.decisions.evict_below(pruned.decision + 1)
        if store.first_seq() < bound:
            self._prune_owed = bound

    def archive_report(self, report: Report) -> None:
        """A worker's report, handed to the loop (DL-545). A report of another round than the
        last asked for, or one that comes once the stop began, owes nothing more. A stop owes
        nothing more until a later round verifies again. A verified range owes the steps up
        to one past its last seq, never past the round's bound, and only when it begins at or
        below the live store's first seq as the loop reads it now: then no unverified row
        lies below its end. One that begins above it owes nothing and stops the archive. Only
        a completed round says the archive works again and carries its lineage."""
        # a line states what the worker committed, so it is written whatever the round
        # (DL-602)
        for line in report.lines:
            best_effort_report(line)
        if report.round != self._archive_round or self.draining:
            return
        if report.stopped is not None:
            self._archive_stops(report.stopped)
            return
        if report.verified is not None:
            assert self.journal is not None  # a worker is armed on an engine with a store
            first = self.journal.store.first_seq()
            if report.verified[0] > first:
                self._archive_stops(
                    f"a verified range begins at seq {report.verified[0]}, above the live"
                    f" store's first seq {first}: the rows below it are not verified"
                )
                return
            assert self._archive_bound is not None  # a round's report follows its request
            self._archive_verified = report.verified[1]
            self._prune_owed = min(report.verified[1] + 1, self._archive_bound)
            self._activity.set()
        if report.completed:
            self._archive_lineage = (report.histories, report.last_seq)
            if self._archive_stopped is not None:
                self._archive_stopped = None
                best_effort_report("dsl41: the archive works again; pruning goes on (DL-545)")

    def _archive_stops(self, reason: str) -> None:
        """The archive stopped: one line when it begins, not one a round; nothing is owed."""
        if self._archive_stopped is None:
            best_effort_report(
                f"dsl41: WARNING: the archive stopped, so pruning waits: {reason} (DL-545)"
            )
        self._archive_stopped = reason
        self._archive_verified = None
        self._prune_owed = None

    # ---- the run root's files (DL-557)

    def _retention_round(self, wall: datetime) -> None:
        """Begin a round of the run root's file retention at the first snapshot after a start,
        and then at the first snapshot `retention.EVERY` after the last round began, never in
        the stop drain; a snapshot is never taken while recovering. A round still owed is
        ended first, and a worker still listing is asked to stop and left: no join on the loop.
        The worker lists the run root against the first row's stamp now, less a day; each
        step reads the horizon again (DL-557)."""
        if self.run_root is None or self.draining:
            return
        if self._retention_began is not None and wall - self._retention_began < retention.EVERY:
            return
        assert self.journal is not None  # a snapshot was just stored
        self._retention_began = wall
        self._retention_end()
        if self._retention_worker is not None:
            self._retention_worker.stop()
        number = 1 if self._retention is None else self._retention.number + 1
        first = self.journal.store.first_at()
        self._retention = retention.Round(number, first)
        before = retention.horizon(first, first)
        assert before is not None  # the snapshot's own record is retained
        worker = retention.RetentionWorker(self.run_root, before, number, self.retention_report)
        worker.start()
        self._retention_worker = worker

    def retention_report(self, number: int, listing: retention.Listing) -> None:
        """A round's listing, handed to the loop (DL-557). A listing of another round than the
        last begun, or one that comes once the stop began, owes nothing."""
        round = self._retention
        assert round is not None  # a listing follows the round that asked for it
        if round.number != number or self.draining:
            return
        round.listed(listing)
        if round.owed:
            self._activity.set()
        else:
            self._retention_end()

    def _owed_files(self) -> bool:
        """Whether the loop owes a file step and may take it now: at an applied boundary, not
        recovering and not in the stop drain (DL-557)."""
        owed = self._retention is not None and bool(self._retention.owed)
        return owed and self.at_applied_boundary and not self.draining

    def _retention_step(self) -> None:
        """One owed file step once the run root's lock is proved (S6b): what the open records
        and the update keep is read now, and so is the horizon (DL-557)."""
        assert self.journal is not None and self.run_root is not None
        assert self._retention is not None  # `_owed_files` said so
        self.journal.prove()  # an engine that lost the root removes nothing (S6b)
        round = self._retention
        expired = self.launch_settings.get("expired_dir")
        retention.step(
            self.run_root,
            round,
            before=retention.horizon(round.first_at, self.journal.store.first_at()),
            runs=retention.kept_runs(self.journal.open),
            plans=self.update.token is not None or self.update.preparing(),
            # the staged read's plan stays while it is staged (DL-569)
            staged=None if self.update.staged is None else self.update.staged.token,
            expired=None if expired is None else Path(str(expired)),
        )
        if not round.owed:
            self._retention_end()

    def _retention_end(self) -> None:
        """End the round: its one line on standard error when it removed something or met an
        error (DL-557)."""
        round = self._retention
        if round is None or round.ended:
            return
        round.ended = True
        expired = self.launch_settings.get("expired_dir")
        line = round.summary(None if expired is None else str(expired))
        if line is not None:
            best_effort_report(line)

    async def _stop_retention(self) -> None:
        """End the round, with its line for what its steps did, then stop its listing and wait
        for it off the loop within `STOP_DEADLINE_S`. A listing only reads, so one that
        outlives the wait is left; it reports nothing once stopped (DL-557)."""
        self._retention_end()
        worker = self._retention_worker
        if worker is not None:
            worker.stop()
            await asyncio.to_thread(worker.join, STOP_DEADLINE_S)

    def archive_view(self) -> dict[str, Any]:
        """The `status` answer's `archive` block (DL-545): `state` is `off`, `working` or
        `stopped` with its `reason`; `verified_through` is the highest live seq this run has
        verified, `histories` the count of the root's histories the archive holds and
        `last_seq` the last seq of the newest history list it recorded, each null before it is
        known. An engine with a store file and `archive_days` above 0 that was given no worker
        prunes without a copy, and its `off` says so."""
        if self.archive is None or self.journal is None:
            unarmed = (
                self.settings is not None
                and self.settings.archive_days > 0
                and self.journal is not None
                and self.journal.path is not None
            )
            if not unarmed:
                return {"state": "off"}
            return {"state": "off", "reason": UNARMED}
        view: dict[str, Any] = {"state": "working"}
        if self._archive_stopped is not None:
            view = {"state": "stopped", "reason": self._archive_stopped}
        view["verified_through"] = self._archive_verified
        lineage = self._archive_lineage
        view["histories"] = None if lineage is None else lineage[0]
        view["last_seq"] = None if lineage is None else lineage[1]
        return view


def facts_of(attempt: OpenAttempt, *, reconciled: bool = False) -> AttemptFacts:
    """The facts of an attempt the open table holds. Its wrapper, if it has one, belonged to
    an earlier engine or has exited."""
    # a store holds a run root, and every attempt dispatched under one names its spool
    assert attempt.spool is not None
    return AttemptFacts(
        attempt.attempt,
        attempt.job,
        attempt.run_number,
        attempt.ordinal,
        Path(attempt.spool),
        dict(attempt.env),
        attempt.after,
        exited=True,
        reconciled=reconciled,
    )


def _names_tombstone(oracle: Oracle, attempt: Attempt) -> bool:
    """Whether the input names a job an update removed (its tombstone is no row)."""
    named = attempt.payload.get("job")
    return isinstance(named, str) and named in oracle.store.tombstones


def outcome_kind(result: object) -> str:
    """How the live adapter's result says its attempt ended: an exit code or an observed signal
    is `natural`; a launch that never happened is `spawn_failed`; a wrapper that left no record
    is `unobservable`. The plan is `complete` for each: the live path feeds the adapter's result
    as the oracle mapping names it (spec-wiring 1b)."""
    if isinstance(result, Failed):
        return "spawn_failed" if "spawn failed" in result.cause else "unobservable"
    return "natural"


def _evidence_of(outcome: AttemptOutcome) -> dict[str, Any]:
    """What an observed attempt's `outcome` record keeps: the wrapper's record, the error of a
    spawn that failed, or a quarantine's reason (spec-restart §7)."""
    body: dict[str, Any] = {} if outcome.record is None else asdict(outcome.record)
    if outcome.error is not None:
        body["error"] = outcome.error
    if outcome.note is not None:
        body["note"] = outcome.note
    return {key: value for key, value in body.items() if value is not None}


def feed_step(payload: Mapping[str, object]) -> dict[str, Any]:
    """A plan step that feeds the completion STATUS `payload` carries."""
    return {"step": "feed", "payload": dict(payload)}


def outcome_record(
    attempt: str,
    job: str,
    run_number: int,
    kind: str,
    payload: Mapping[str, object],
    at: datetime,
    *,
    cause: str | None = None,
) -> Record:
    """One attempt's `outcome` record."""
    body: dict[str, Any] = {
        "attempt": attempt,
        "job": job,
        "run_number": run_number,
        "outcome": kind,
        "status": {k: v for k, v in payload.items() if k not in ("job", "run_number")},
        "at": at.isoformat(),
    }
    if cause is not None:
        body["cause"] = cause
    return Record(at, "outcome", None, None, body)


def plan_record(
    attempt: str,
    job: str,
    run_number: int,
    plan: str,
    steps: list[dict[str, Any]],
    at: datetime,
    **extra: Any,
) -> Record:
    """One outcome's `follow_up` plan."""
    return Record(
        at,
        "follow_up",
        None,
        None,
        {
            "event": "plan",
            "attempt": attempt,
            "job": job,
            "run_number": run_number,
            "plan": plan,
            "steps": steps,
            **extra,
        },
    )
