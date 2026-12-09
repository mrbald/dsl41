"""Admission: the frozen order every input takes, and the record it leaves.

Normative spec (S2): docs/runner-design.md ss7 and docs/control-protocol.md ss3. The
concurrency-model ss4 (admission), ss2 (identity) and ss6 (envelope) references resolve through
DL-424 and DL-428. Bare `ssN` elsewhere in the runner means docs/runner-design.md; references
in this module name their document.

One admission rule covers every input (concurrency-model ss4): scheduler ticks, adapter
completions, reconciliation injections and standalone time observations take the path operator
commands take:

    dedup -> stamp -> dry-check -> apply the time half
          -> decide -> feed or reject -> commit input and decision -> dispatch

- Dedup precedes admission. A retry that already has a decision is answered from the index and
  consumes no index, leader timestamp or time observation, so a retry storm cannot walk the
  clock forward (CM-05).
- The time half applies before the decision. The batch is `TimeAdvanced(at)` plus the attempt,
  and the timers due at or before `at` fire first, so a term_run_time kill lands before the gate
  reads the status it gates on (CM-04). `Oracle.batch` holds both halves in one transaction, so
  the pair moves each entity one revision (ss3).
- The time half applies even when the attempt is rejected: a rejected completion still carries a
  real clock observation, and the kill it let fire is already acted on. The batch carries both
  halves in one record, so a crash cannot tear it (DL-111).

The decision index (`request_id` -> `ApplyResult`) makes a retry idempotent and replay two-pass.
The input and its result commit in one store transaction (DL-428). Replay first builds the
index, then applies each input under its durable decision, without recomputing the gate.
An input with no decision is an inconsistent store and is refused.

Preconditions are mandatory (concurrency-model ss0). An externally requested mutation names the
revision its author read, or it is refused; there is no opt-out and no `"any"`. `parse_envelope`
is the one place that refuses it, so every transport reaches the same verdict (ss10 socket).
The S5 relay is outside the engine contract (DL-424).

An input fails in one of two ways, recorded differently:

- Refused (steps 1-2): bad framing, an absent or malformed `expect`, a `baseline_id` from another
  run, a reused `request_id`. Nothing is appended, no index is consumed, no clock moves. The dry apply, after step 3's clock check and before the frontier moves, refuses
  the same way when a control input's apply raises on a fork of the oracle (`apply_faulted`).
- Rejected (step 6): the envelope was good and the entity moved since the caller's read. It
  consumed an index and its time half fired timers, so it is recorded as a decision.

An engine-made input has nobody to hear a refusal. If its dry apply raises and the time half
alone applies, the input is logged with a rejected decision under `engine_apply_faulted` and only
its time half applies. If the time half raises too, the engine stops before logging
(`TimeHalfStop`). `classify_fault` chooses between these fault paths.

One engine holds a run root (`leader.lock`, DL-99), so admission checks no leader term.
"""

from __future__ import annotations

import hashlib
import json
import reprlib
import sys

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dsl41.oracle import Oracle
from dsl41.oracle_facts import PreparedStart
from dsl41.canon import CanonError, canonical_bytes, is_scalar_string, is_wire_int
from dsl41.job_schedule import (
    DiscardedDecision,
    DiscardedScheduledStart,
    StartCalculationRefused,
    ScheduleFault,
    ScheduleInput,
    ScheduleRelease,
    ScheduleResume,
    ScheduleSettlement,
    ScheduleTick,
)
from dsl41.job_timer import CalendarEvaluationRefused
from dsl41.oracle_state import (
    CascadeDepthError,
    INJECTABLE_STATUSES,
    LIVE,
    TERMINAL,
    Event,
    LIVE_OR_QUEUED,
    EventKind,
    JobRuntime,
    ProtectedRun,
    RuntimeState,
    TraceEntry,
)
from dsl41.runner_clock import EngineError
from dsl41.runner_codes import Code, Rejection
from dsl41.state_machine import (
    Context,
    Executor,
    Region,
    Row,
    State,
    Statechart,
    StatechartError,
)
from dsl41.state_machine import Event as ChartEvent

#: The control socket accepts only v5, including reread, tokenless update and KILLJOB
#: kill_signals. Every bundled client uses the same stamp (DL-498).
PROTOCOL_VERSION = 5

#: Retired control dialects refuse by name at both doors (protocol-evolution ss6, DL-498).
RETIRED_PROTOCOL_VERSIONS = {1: "DL-90", 2: "DL-118", 3: "DL-498", 4: "DL-498"}


def version_refusal(version: object) -> str | None:
    """Accept v5; name retired dialects and keep unknown values distinct (DL-498)."""
    if is_wire_int(version):
        if version == PROTOCOL_VERSION:
            return None
        if version in RETIRED_PROTOCOL_VERSIONS:
            return (
                f"control protocol v{version} is retired ({RETIRED_PROTOCOL_VERSIONS[version]});"
                f" this engine speaks v{PROTOCOL_VERSION}"
            )
    return f"protocol version {version!r}: this engine speaks v{PROTOCOL_VERSION}"


#: Sources whose events are engine-made completions and pass the stale gate. Externally injected
#: STATUS keeps sendevent CHANGE_STATUS parity and is never gated: it may overwrite a terminal
#: status. The source field alone decides (DL-68), so replay reaches the live verdict.
COMPLETION_SOURCES: frozenset[str] = frozenset({"adapter", "reconcile"})

#: The request-id prefix the engine reserves. An input the engine makes is named
#: `engine:<index>` (`Engine._attempt`); a client id in that space could be overwritten by a later
#: engine-made input. `parse_envelope` refuses such an id (control-protocol ss3).
ENGINE_REQUEST_ID_PREFIX = "engine:"

#: This build's event alphabet: an `input` record whose kind is outside it refuses by name
#: (protocol-evolution ss1 as amended by DL-158).
_EVENT_KINDS: frozenset[str] = frozenset(get_args(EventKind))


def fingerprint(
    *,
    baseline_id: str,
    kind: str | None,
    payload: Mapping[str, Any],
    source: str | None,
    expect: Mapping[str, int] | None = None,
    claimed_actor: str | None = None,
) -> str:
    """The complete semantic envelope, hashed (concurrency-model ss6).

    `at` and the transport framing are absent: two deliveries of one command differ only there,
    and hashing them would defeat dedup. `expect` is in: the same verb at two revisions is two
    commands.
    """
    return hashlib.sha256(
        json.dumps(
            {
                "baseline_id": baseline_id,
                "verb": kind,
                "payload": payload,
                "source": source,
                "expect": dict(expect) if expect is not None else None,
                "claimed_actor": claimed_actor,
            },
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()


class EnvelopeError(EngineError):
    """A request refused at the door (concurrency-model ss4 step 1). Its message names the field
    and what a good one looks like. Its `code` is required: the raise site names the reason and
    the socket answers it (control-protocol ss2)."""

    code: Code

    def __init__(self, message: str, *, code: Code) -> None:
        super().__init__(message, code=code)


class Envelope(BaseModel):
    """The ss6 command envelope, minus the transport framing and the verb
    itself. What a caller must say about a mutation beyond what it does."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    #: the revisions this command was composed against, ss6-namespaced; mandatory (ss0)
    expect: dict[str, int]
    #: a client hint. Without an access map the claim stands as sent; with one the server
    #: overwrites it with the authenticated principal before it is fingerprinted or journaled
    #: (access-model ss3, DL-146/147).
    claimed_actor: str | None = None


def addressed_key(kind: str, payload: Mapping[str, Any]) -> str:
    """The one entity a verb addresses, in the ss6 `job:` / `global:` key space that
    `RuntimeState.revision` reads. `expect` names only this entity (ss6): others move constantly,
    such as a box cascade bumping every member."""
    if kind == "SET_GLOBAL":
        name = payload.get("name")
        if not isinstance(name, str) or not name:
            raise EnvelopeError("SET_GLOBAL addresses a global by name", code="invalid_argument")
        return RuntimeState.global_key(name)
    job = payload.get("job")
    if not isinstance(job, str) or not job:
        raise EnvelopeError(f"{kind} addresses a job by name", code="invalid_argument")
    return RuntimeState.job_key(job)


def refuse_reserved_request_id(request_id: str) -> None:
    """Raise `EnvelopeError` for a client request id in the engine's name space
    (`ENGINE_REQUEST_ID_PREFIX`). `parse_envelope` calls it."""
    if request_id.startswith(ENGINE_REQUEST_ID_PREFIX):
        raise EnvelopeError(
            f"request_id {request_id!r} begins with {ENGINE_REQUEST_ID_PREFIX!r}, a prefix the"
            " engine reserves for the inputs it names itself: choose another id",
            code="invalid_argument",
        )


def parse_envelope(request: Mapping[str, Any], *, addressed: str, baseline_id: str) -> Envelope:
    """Steps 1-2's framing half, for every external transport (concurrency-model ss4, ss6).
    Raises `EnvelopeError` naming the field.

    The mandate lives here, not in the socket server, so no transport writes it differently.
    In-process callers holding the `Engine` are its own trust domain and do not come through
    here."""
    if (error := version_refusal(request.get("v"))) is not None:
        raise EnvelopeError(
            error,
            code="unsupported_version",
        )
    named_baseline = request.get("baseline_id")
    if named_baseline != baseline_id:
        raise EnvelopeError(
            f"baseline_id {named_baseline!r} is not this run's {baseline_id!r}:"
            " a revision read from another baseline names nothing here",
            code="baseline_mismatch",
        )
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise EnvelopeError(
            "request_id is required: without one a timed-out command cannot be"
            " retried safely, because nothing could recognise the retry",
            code="invalid_argument",
        )
    refuse_reserved_request_id(request_id)
    actor = request.get("claimed_actor")
    if actor is not None and not isinstance(actor, str):
        raise EnvelopeError(
            f"claimed_actor must be a string, got {actor!r}", code="invalid_argument"
        )
    # PR-10a: every envelope string that reaches the WAL is a Unicode scalar string, so the log
    # stays canonical JSON. The payload's strings are the verb's business.
    for name, value in (("request_id", request_id), ("claimed_actor", actor)):
        if isinstance(value, str) and not is_scalar_string(value):
            raise EnvelopeError(
                f"{name} carries an unpaired surrogate (PR-10a)", code="invalid_argument"
            )
    return Envelope(
        request_id=request_id,
        expect=_parse_expect(request, addressed=addressed),
        claimed_actor=actor,
    )


def _parse_expect(request: Mapping[str, Any], *, addressed: str) -> dict[str, int]:
    """ss3's precondition, read off the request. This is the one place that rule is
    written."""
    expect = request.get("expect")
    if expect is None:
        raise EnvelopeError(
            f'expect is required: name the revision you read, as {{"{addressed}": N}}'
            f" (read it from `status`/`global`; 0 means the entity is still"
            " absent)",
            code="expect_required",
        )
    if not isinstance(expect, dict):
        raise EnvelopeError(
            f'expect must be an object like {{"{addressed}": N}}, got {expect!r}',
            code="invalid_argument",
        )
    if set(expect) != {addressed}:
        raise EnvelopeError(
            f"expect names {sorted(expect)} but this command addresses {addressed!r}:"
            " a precondition names the addressed entity and nothing else",
            code="invalid_argument",
        )
    revision = expect[addressed]
    if not is_wire_int(revision) or revision < 0:
        raise EnvelopeError(
            f"expect[{addressed!r}] must be a revision (a non-negative integer)",
            code="invalid_argument",
        )
    return {addressed: revision}


class OwedTerminal(BaseModel):
    """The exact unfinished terminal step a clear may complete with its own admission."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attempt: str
    seq: Annotated[int, Field(strict=True, gt=0)]
    payload: dict[str, Any]


class Attempt(BaseModel):
    """One admitted input, as it goes into the log (concurrency-model ss4
    step 4). `at` is the engine's timestamp and doubles as the batch's
    `TimeAdvanced`; `kind` absent means a standalone time observation.
    ss4 admits both by one rule.

    `expect` absent means an input the engine raised itself -- a timer, a
    scheduler tick, an adapter completion. ss0's mandate is on EXTERNALLY
    REQUESTED mutations; a cascade or a time observation is a consequence of
    applying an input, and an operator cannot hold a revision on state only
    the semantics may change."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    at: datetime
    request_id: str
    fingerprint: str
    kind: str | None = None
    payload: dict[str, Any] = {}
    # `str`, not `EventSource`: replayed from the WAL (`Event.source`)
    source: str | None = None
    expect: dict[str, int] | None = None
    claimed_actor: str | None = None

    schedule: ScheduleInput | None = None
    protected_runs: tuple[ProtectedRun, ...] = ()
    clear_terminal: OwedTerminal | None = None
    terminal_step: OwedTerminal | None = None

    @model_validator(mode="after")
    def _trusted_schedule(self) -> Attempt:
        if self.kind == "CLEAR_SCHEDULE_FAULT" and (
            self.source != "control"
            or self.expect is None
            or f"job:{self.payload.get('job')}" not in self.expect
        ):
            raise ValueError("schedule clear requires the intended job revision")
        if self.clear_terminal is not None and (
            self.kind != "CLEAR_SCHEDULE_FAULT"
            or self.clear_terminal.payload.get("job") != self.payload.get("job")
        ):
            raise ValueError("clear terminal work names the wrong input or job")
        if self.terminal_step is not None and (
            self.kind != "STATUS"
            or self.source not in ("adapter", "reconcile")
            or self.expect is not None
            or self.terminal_step.payload.get("job") != self.payload.get("job")
            or self.terminal_step.payload.get("run_number") != self.payload.get("run_number")
        ):
            raise ValueError("terminal step names a different completion input")
        if self.schedule is None:
            return self
        if (
            self.source != "scheduler"
            or self.expect is not None
            or self.claimed_actor is not None
            or self.request_id != f"{ENGINE_REQUEST_ID_PREFIX}{self.index}"
        ):
            raise ValueError("scheduled work requires a trusted engine input")
        if isinstance(self.schedule, ScheduleTick):
            if self.kind != "STARTJOB" or self.payload != {"job": self.schedule.job}:
                raise ValueError("tick and STARTJOB payload disagree")
            if self.schedule.occurrence.due > self.at:
                raise ValueError("tick cannot be admitted before its due instant")
        else:
            if self.kind is not None or self.payload:
                raise ValueError("RESUME carries no client verb")
            if not self.schedule.opening <= self.at <= self.schedule.admission_floor:
                raise ValueError("RESUME stamp must lie between its opening and admission floor")
        return self

    @property
    def verbless(self) -> bool:
        """A standalone time observation: no oracle verb, such as the opening release. It is all
        time half, so a fault in it is never quarantined (concurrency-model ss4)."""
        return self.kind is None

    @property
    def engine_made(self) -> bool:
        """An input the engine made itself, which nobody would hear refused (concurrency-model
        ss4): a tick, a completion, a time observation. Every other input is a
        control input: it crossed the socket with `expect` (ss0), or an in-process script raised
        it with the `control` source. An unattributed event (the bisimulation harness) is
        engine-made. It reads the logged attempt alone, so live and journal narration agree."""
        return self.expect is None and self.source != "control"

    def event(self) -> Event | None:
        if self.kind is None:
            return None
        if self.kind not in _EVENT_KINDS:
            # protocol-evolution ss1 (DL-158): an unknown kind refuses by name. A wider-alphabet
            # writer and a corrupt record land here alike
            raise EngineError(
                f"input {self.index} carries event kind {self.kind!r}, which this"
                " build's event alphabet does not include"
                f" (kinds: {', '.join(sorted(_EVENT_KINDS))})"
            )
        return Event(
            at=self.at,
            kind=self.kind,  # type: ignore[arg-type]
            payload=dict(self.payload),
            source=self.source,
        )


class StopNoop(BaseModel):
    """An accepted KILL that left the first stop's effect and authority in force."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: ProtectedRun
    revision: Annotated[int, Field(strict=True, ge=0)]
    reason: Literal["first_stop_pending"] = "first_stop_pending"


class ApplyResult(BaseModel):
    """What one admitted input decided (concurrency-model ss4 step 7), with
    the revisions it moved -- the ss3 changed set, which is what a client
    that named an `expect` needs back and what a later precondition will be
    checked against.

    `code` is the stable code of a rejection's reason (period-model ss2.3).
    The model holds only that an application carries none. That a native
    rejection carries one is the WRITER's rule (`Journal.decision`), so a
    record written before codes existed still reads, with `code` None. A
    stored code is opaque here: `str`, never checked against the registry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    request_id: str
    decision: Literal["applied", "rejected"]
    reason: str | None = None
    code: str | None = None
    revisions: dict[str, int] = {}
    schedule_settlements: tuple[ScheduleSettlement, ...] = Field(default=(), exclude=True)
    schedule_faults: tuple[ScheduleFault, ...] = Field(default=(), exclude=True)
    schedule_release: ScheduleRelease | None = Field(default=None, exclude=True)
    stop_noop: StopNoop | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _reason_iff_rejected(self) -> ApplyResult:
        if (self.decision == "rejected") != (self.reason is not None):
            raise ValueError("a rejection carries its reason and an application carries none")
        if self.decision == "applied" and self.code is not None:
            raise ValueError("an application carries no code")
        if self.stop_noop is not None and (
            self.decision != "applied" or self.stop_noop.owner.stop_cause is None
        ):
            raise ValueError(
                "a stop no-op requires an applied decision and its accepted first stop"
            )
        return self


class Frontiers(BaseModel):
    """The log's own position (concurrency-model ss2), typed so the two
    indices cannot be confused for each other.

    They are genuinely different facts. `committed_index` is what is
    durably ADMITTED -- the commit point, past which an input WILL be
    applied by this engine or by the next one that replays the log.
    `applied_index` is what has a durable decision. The gap between them is
    the crash window, and reading one where the other was meant is how a
    replay silently skips an input. `at` is the leader-timestamp frontier,
    monotone across inputs already admitted but not yet applied (ss4 step
    3).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    committed_index: int = 0
    applied_index: int = 0
    at: datetime | None = None

    @model_validator(mode="after")
    def _applied_never_leads(self) -> Frontiers:
        if self.applied_index > self.committed_index:
            raise ValueError(
                f"applied {self.applied_index} leads committed {self.committed_index}:"
                " a decision without an admission"
            )
        return self

    def admit(self, at: datetime, *, resume: ScheduleResume | None = None) -> Frontiers:
        """Steps 3-4: guard the leader frontier (runner-design ss4 and ss9)."""
        if self.at is not None and at < self.at:
            if resume is None or resume.admission_floor < self.at:
                raise EngineError(
                    f"admission time went backwards: {at} < {self.at}", code="clock_regressed"
                )
            # The repeated RESUME runs its time half at the last actual input.
            at = self.at
        return Frontiers(
            committed_index=self.committed_index + 1,
            applied_index=self.applied_index,
            at=at,
        )

    def record(self, index: int, *, resume: ScheduleResume | None = None) -> Frontiers:
        """Step 7. Results land in admission order because steps 5-7 do not yield, so a gap is a
        lost decision."""
        if index != self.applied_index + 1:
            raise EngineError(
                f"result for index {index} out of order: applied is {self.applied_index}"
            )
        at = self.at
        if resume is not None:
            # Real recovery restores the durable runtime bound when RESUME commits (DL-493).
            at = max(at or resume.admission_floor, resume.admission_floor)
        return Frontiers(committed_index=self.committed_index, applied_index=index, at=at)


class AdmissionRefused(EngineError):
    """Refused at ss4 steps 1-2: nothing appended, no index consumed, no clock moved. Its `code`
    is required, as `EnvelopeError`'s is."""

    code: Code

    def __init__(self, message: str, *, code: Code) -> None:
        super().__init__(message, code=code)


#: The run numbers a fresh event may name and the history index holds: the store's signed
#: 64-bit integers, so an index row never fails a commit its records would pass (DL-539, DL-554).
RUN_NUMBER_MIN: Final = -(2**63)
RUN_NUMBER_END: Final = 2**63

#: The kinds whose payload names no job: SET_GLOBAL names a global, and an alarm is an output
#: whose payload the engine never reads (DL-554).
_JOBLESS_KINDS: Final = frozenset({"SET_GLOBAL", "MUST_START_ALARM", "MUST_COMPLETE_ALARM"})
_JOB_KINDS: Final = frozenset(get_args(EventKind)) - _JOBLESS_KINDS
#: The kinds the oracle reads a `deferred_cause` on: the starts and the TIMER (DL-554).
_START_KINDS: Final = frozenset({"STARTJOB", "FORCE_STARTJOB", "TIMER"})


def fresh_event(ev: Event) -> Event:
    """An event from outside the engine, checked against its kind's payload schema, as the
    engine's own copy: a later change to `ev` changes nothing the engine holds (DL-554).

    Every job event names its `job` as a string. STATUS carries an injectable `status` or an
    integer `exit_code`, and each is checked when present; `run_number` is absent or an integer
    from `RUN_NUMBER_MIN` up to `RUN_NUMBER_END`; `hold` is a boolean, `ended_at` an ISO 8601
    timestamp string and `cause` a string. SET_GLOBAL names a non-empty `name` and a string
    `value`. A start or a TIMER carries `deferred_cause` as a string when present. KILLJOB's
    `kill_signals`, when present, is an array of supported positive signals ending in KILL
    (control-protocol ss3). SEND_SIGNAL's `signals` is an array of 1 to 64 supported positive
    signals (DL-586). Every field can be recorded: its name is a Unicode scalar string
    and its value is in the store's grammar, with no float and no lone surrogate (ss3.2,
    DL-228). A boolean is never an integer; any other `int`, an `IntEnum` member
    included, is taken as its plain integer. A field the schema does not name is left as it
    is.

    Raises `AdmissionRefused` with `invalid_argument`, naming the field, what it expects and
    what came. A replay does not come here: a stored record keeps what its build admitted."""
    owned = ev.model_copy(deep=True)
    payload, kind = owned.payload, owned.kind

    def off(name: str, expected: str) -> AdmissionRefused:
        got = reprlib.repr(payload[name]) if name in payload else "no field"
        return AdmissionRefused(
            f"{kind} payload.{name}: expected {expected}, got {got} (DL-554)",
            code="invalid_argument",
        )

    if kind in _JOB_KINDS and not isinstance(payload.get("job"), str):
        raise off("job", "a string")
    if kind == "STATUS":
        injectable = f"one of {sorted(INJECTABLE_STATUSES)}"
        status = payload.get("status")
        if "status" in payload and not (isinstance(status, str) and status in INJECTABLE_STATUSES):
            raise off("status", injectable)
        if "exit_code" in payload:
            code = _plain_int(payload["exit_code"])
            if code is None:
                raise off("exit_code", "an integer")
            payload["exit_code"] = code
        elif "status" not in payload:
            raise off("status", f"{injectable}, or an integer exit_code")
        if "run_number" in payload:
            run = _plain_int(payload["run_number"])
            if run is None or not RUN_NUMBER_MIN <= run < RUN_NUMBER_END:
                raise off("run_number", "an integer from -2**63 to 2**63 - 1, or no field")
            payload["run_number"] = run
        if "hold" in payload and not isinstance(payload["hold"], bool):
            raise off("hold", "a boolean")
        if "ended_at" in payload and not _is_timestamp(payload["ended_at"]):
            raise off("ended_at", "an ISO 8601 timestamp string")
        if "cause" in payload and not isinstance(payload["cause"], str):
            raise off("cause", "a string")
    elif kind == "SET_GLOBAL":
        name = payload.get("name")
        if not (isinstance(name, str) and name):
            raise off("name", "a non-empty string")
        if not isinstance(payload.get("value"), str):
            raise off("value", "a string")
    elif kind in _START_KINDS and "deferred_cause" in payload:
        if not isinstance(payload["deferred_cause"], str):
            raise off("deferred_cause", "a string")
    elif kind == "KILLJOB" and "kill_signals" in payload:
        from dsl41.runtime_policy import MAX_KILL_SIGNALS

        signals = _kill_signals(payload["kill_signals"])
        if signals is None:
            raise off(
                "kill_signals",
                f"an array of at most {MAX_KILL_SIGNALS} supported positive signals ending in"
                " KILL (9)",
            )
        payload["kill_signals"] = signals
    elif kind == "SEND_SIGNAL":
        from dsl41.runtime_policy import MAX_SEND_SIGNALS, send_signals

        value = payload.get("signals")
        try:
            payload["signals"] = list(
                send_signals(
                    [_plain_int(n) for n in value] if isinstance(value, (list, tuple)) else value
                )
            )
        except ValueError:
            raise off(
                "signals", f"an array of 1 to {MAX_SEND_SIGNALS} supported positive signals"
            ) from None
    # every field can be recorded: its name a Unicode scalar string, its value in the store's
    # grammar, with no float and no lone surrogate (ss3.2, DL-228, DL-554)
    for name, value in payload.items():
        if not is_scalar_string(name):
            raise AdmissionRefused(
                f"{kind} payload: the field name {name!r} is not a Unicode scalar string (DL-554)",
                code="invalid_argument",
            )
        try:
            canonical_bytes(value)
        except CanonError:
            raise off(name, "a value the store can record (no float, no lone surrogate)") from None
    return owned


def _plain_int(value: object) -> int | None:
    """A payload integer as a plain `int`, or None: a boolean is not one (DL-152, DL-554)."""
    return int(value) if isinstance(value, int) and is_wire_int(value) else None


def _is_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _kill_signals(value: object) -> list[int] | None:
    """KILLJOB's signal override as a plain list, or None when it is off the contract's type
    (control-protocol ss3, DL-462)."""
    from dsl41.runtime_policy import RuntimePolicySettings

    if not isinstance(value, (list, tuple)):
        return None
    try:
        settings = RuntimePolicySettings.model_validate(
            {"kill_signals": [_plain_int(n) for n in value]}
        )
    except ValueError:
        return None
    return list(settings.kill_signals)


class TimeHalfStop(EngineError):
    """An engine-made input whose time half raises on a fork: the timers due at its stamp, the
    opening release, or the lazy clock checks (concurrency-model ss4). It is raised before the
    frontier moves and before the append, so the log stays clean. `dsl41 run` exits 6 and the
    engine unit does not restart it; resume stops the same way until a build fixes the fault.

    `cause` is what the time half raised alone; `full`, when it differs, is what the whole apply
    raised, named as context."""

    def __init__(self, attempt: Attempt, cause: Exception, full: Exception | None = None) -> None:
        note = _whole_input_note(cause, full)
        context = "" if note is None else f" ({note})"
        super().__init__(
            f"engine stopped before admitting input {attempt.index}"
            f" ({describe_input(attempt)} at {attempt.at.isoformat()}): its time half"
            f" raised {type(cause).__name__}: {cause}{context}. Nothing was logged;"
            " deploy a build that fixes the fault, then resume"
        )


class RequestCollision(AdmissionRefused):
    """One `request_id`, two different commands; answering the second from the first's decision
    would apply neither.

    `original` is the decision the id holds, or None while its attempt is undecided (DL-217). It
    lets the socket tell a caller whose retry does not match the first command, without making
    that decision the retry's outcome."""

    def __init__(self, message: str, *, original: ApplyResult | None = None) -> None:
        super().__init__(message, code="request_id_reused")
        self.original = original


#: The stderr prefix of a quarantined input (concurrency-model ss4); the runbook's watch table
#: alerts on it.
QUARANTINE_LOG_PREFIX: Final = "dsl41: input quarantined"


def report_quarantine(result: ApplyResult) -> None:
    """One stderr line for an input quarantined under `engine_apply_faulted`, written by the
    live engine once its decision is durable or by resume. Best effort, like
    `runner_journal.best_effort_report`, which imports this module: a failed write is dropped."""
    try:
        sys.stderr.write(f"{QUARANTINE_LOG_PREFIX}: input {result.index}: {result.reason}\n")
    except Exception:  # noqa: BLE001, S110 -- a report that cannot be made is dropped
        # never raise between a decision and its answer
        pass


# ---- one request id's in-flight window as a statechart (concurrency-model ss4)
#
# `ADMISSION` is the declaration (docs/statechart-engine.md). The decision index holds one
# instance per request id between `note` and `record`, keyed by `(index, request_id)`, on the
# engine's executor or its own when read offline. In live admission both precede the input/decision
# transaction; replay reconstructs them from committed records (DL-428). `note` starts the
# instance in `admitted`; `record` posts the decision and forgets the now-final instance in the
# same call. Dedup and the refusals before admission (a dry apply that refuses) post nothing.
#
# `decide` carries the `ApplyResult`; its decision is the partition the rows in `admitted` read.
# `input` carries the fingerprint of an input that names an open id; the guards compare it with
# the attempt's, the instance's data. An input that names a decided id never reaches the chart:
# the index answers an exact retry from the stored decision and refuses a reused id carrying it
# (DL-217, CM-05). A resting instance per decided id would hold a whole period's inputs in
# memory. The rows have no actions: the index writes its maps after the microstep. A final
# state ignores every event (statechart-engine ss10, DL-380); no tier path posts one there. A
# gap in the chart is a `StatechartError`, which stops the engine with exit 7
# (statechart-engine ss5).

#: The decision of an admitted input; its payload is the `ApplyResult`.
DECIDE: Final = "decide"
#: An input that names an open request id; its payload is the input's fingerprint.
INPUT: Final = "input"


# -- the guards. Each docstring is its rows' prose.


def _applied(ctx: Context) -> bool:
    """The decision is `applied`: the gate passed, or a replayed durable decision
    says applied."""
    result: ApplyResult = ctx.event.payload
    return result.decision == "applied"


def _rejected(ctx: Context) -> bool:
    """The decision is `rejected`: a precondition or the stale-completion gate
    rejected the input, the input was quarantined, or a replayed durable
    decision says rejected."""
    result: ApplyResult = ctx.event.payload
    return result.decision == "rejected"


def _same(ctx: Context) -> bool:
    """The input carries the fingerprint the attempt was admitted under."""
    attempt: Attempt = ctx.data
    return bool(ctx.event.payload == attempt.fingerprint)


def _other(ctx: Context) -> bool:
    """The input carries another fingerprint than the attempt's."""
    return not _same(ctx)


#: One request id from `note` to `record` (concurrency-model ss4, DL-428),
#: one instance per id in flight.
ADMISSION: Final = Statechart(
    name="admission",
    root=State(
        "admission",
        regions=(
            Region(
                "window",
                "admitted",
                (
                    State("admitted"),
                    State("applied", final=True),
                    State("rejected", final=True),
                ),
            ),
        ),
    ),
    rows=(
        Row(
            "admission.02",
            "admitted",
            DECIDE,
            "applied",
            guard="applied",
            cite="concurrency-model ss4 steps 5-7, DL-118",
            note="The decision line.",
        ),
        Row(
            "admission.03",
            "admitted",
            DECIDE,
            "rejected",
            guard="rejected",
            cite="concurrency-model ss4, DL-235, DL-272, DL-320",
            note="The decision line, with its stored code.",
        ),
        Row(
            "admission.09",
            "admitted",
            INPUT,
            guard="other",
            kind="refusal",
            code="request_id_reused",
            cite="concurrency-model ss4 step 2, DL-217",
            note="Refuse request_id_reused, with no decision to carry.",
        ),
        Row(
            "admission.10",
            "admitted",
            INPUT,
            guard="same",
            kind="internal",
            cite="concurrency-model ss4 step 2",
            note=(
                "The index raises an EngineError: a second writer is applying inputs, or"
                " steps 5-7 yielded. The engine stops."
            ),
        ),
    ),
    guards={
        "applied": _applied,
        "rejected": _rejected,
        "same": _same,
        "other": _other,
    },
    clock="logical",
)


class DecisionIndex:
    """`request_id` -> the decision that request got, plus the fingerprint it was admitted under
    (concurrency-model ss4 step 2).

    An id noted and not yet recorded is an `ADMISSION` instance in `machines`, keyed
    by `key(request_id)`; once decided, the stored `ApplyResult` is the memory and the instance is
    gone. An engine's index runs on the engine's executor (statechart-engine ss11); an offline
    index makes its own. Two indexes on one executor never share a key."""

    def __init__(self, machines: Executor | None = None) -> None:
        self.machines = machines if machines is not None else Executor()
        self._results: dict[str, ApplyResult] = {}
        self._by_index: dict[int, ApplyResult] = {}
        self._fingerprints: dict[str, str] = {}
        #: the decisions this index did not see, by request id, with the fingerprint each was
        #: admitted under: the store's, for an engine that restarted from a snapshot
        #: (`Store.find_request`). None when the index holds every decision
        self.fallback: Callable[[str], tuple[ApplyResult, str] | None] | None = None

    def key(self, request_id: str) -> tuple[DecisionIndex, str]:
        """The executor's key of a request id's instance: this index and the id."""
        return (self, request_id)

    def __repr__(self) -> str:
        """What a statechart error's report shows for the index in a key; the identity tells two
        indexes on one executor apart."""
        return f"decisions@{id(self):x}"

    def state(self, request_id: str) -> str | None:
        """`admitted` | `applied` | `rejected`, or None for an unseen id: the stored decision,
        else the open instance's leaf."""
        result = self._results.get(request_id)
        if result is not None:
            return result.decision
        if request_id not in self._fingerprints:
            return None
        (leaf,) = self.machines.active(self.key(request_id)) - {ADMISSION.root.name}
        return leaf

    def note(self, attempt: Attempt) -> None:
        """The id's instance starts in `admitted`, with the attempt as data (DL-428).

        An id that already has an attempt is refused before any start, because the log
        disagrees with itself. The fingerprint is stored before the entry runs, so a failed
        entry leaves the index and the executor agreeing that the id is in flight."""
        request_id = attempt.request_id
        decided = self._results.get(request_id)
        if decided is not None:
            raise self._fault(
                request_id,
                f"an attempt at index {attempt.index} for a request id decided at index"
                f" {decided.index} ({decided.decision}): the log disagrees with itself",
                ChartEvent(INPUT, attempt.fingerprint),
            )
        if request_id in self._fingerprints:
            first: Attempt = self.machines.data(self.key(request_id))
            raise self._fault(
                request_id,
                f"an attempt at index {attempt.index} for a request id in flight since index"
                f" {first.index}: the log disagrees with itself",
                ChartEvent(INPUT, attempt.fingerprint),
            )
        self.machines.start(self.key(request_id), ADMISSION, attempt)
        self._fingerprints[request_id] = attempt.fingerprint
        self.machines.run()

    def record(self, result: ApplyResult) -> None:
        """Step 7: the instance takes the decision, the index stores it and forgets the final
        instance. A decision for an id with no attempt in flight is refused before any post."""
        request_id = result.request_id
        if request_id not in self._fingerprints or request_id in self._results:
            raise self._fault(
                request_id,
                f"a decision at index {result.index} for a request id with no attempt in flight",
                ChartEvent(DECIDE, result),
            )
        key = self.key(request_id)
        self.machines.dispatch(key, ChartEvent(DECIDE, result))
        self._results[request_id] = result
        self._by_index[result.index] = result
        self.machines.forget(key)

    def _fault(self, request_id: str, message: str, event: ChartEvent) -> StatechartError:
        """A fault of the log or the engine, refused before any post (statechart-engine ss5). An
        id in flight gets the executor's facts; an id with none gets the machine, key, item,
        payload and any stored decision."""
        key = self.key(request_id)
        error = StatechartError(f"{ADMISSION.name} {key!r}: {message}")
        if request_id in self._fingerprints and request_id not in self._results:
            return self.machines.explain(error, key, event)
        error.facts = [
            ("machine", ADMISSION.name),
            ("instance", repr(key)),
            ("active", "no instance"),
            ("item", f"the event {event.name}"),
            ("payload", reprlib.repr(event.payload)),
        ]
        decided = self._results.get(request_id)
        if decided is not None:
            error.facts.append(("stored decision", f"{decided.decision} at index {decided.index}"))
        return error

    def for_index(self, index: int) -> ApplyResult | None:
        return self._by_index.get(index)

    def evict_below(self, index: int) -> None:
        """Forget every decision at an index below `index`: the ones the store's retention
        pruned, whose request ids are free again (spec-journal). Decisions are recorded in index
        order, so the oldest are first; an id in flight has no decision and stays."""
        while self._by_index:
            found = next(iter(self._by_index))
            if found >= index:
                break
            result = self._by_index.pop(found)
            # one decision per request id: the id's entries are this decision's
            del self._results[result.request_id]
            del self._fingerprints[result.request_id]

    def lookup(self, request_id: str, fingerprint: str) -> ApplyResult | None:
        """The prior decision for an exact retry, or None for an unseen request. Raises on a
        reused id, carrying its decision (DL-217), and on an id with no decision yet, which
        means a second writer.

        A decided id is answered here, before any post; only an id in flight asks its
        instance."""
        seen = self._fingerprints.get(request_id)
        if seen is None:
            earlier = None if self.fallback is None else self.fallback(request_id)
            if earlier is None:
                return None
            stored, admitted_under = earlier
            if admitted_under != fingerprint:
                raise _collision(request_id, stored)
            return stored
        result = self._results.get(request_id)
        if result is None:
            (outcome,) = self.machines.dispatch(
                self.key(request_id), ChartEvent(INPUT, fingerprint)
            )
            if outcome.refusals:
                raise _collision(request_id, None)
            raise EngineError(
                f"request_id {request_id!r} is admitted but undecided: a second writer"
                " is applying inputs, or steps 5-7 yielded"
            )
        if seen != fingerprint:
            raise _collision(request_id, result)
        return result


def _collision(request_id: str, original: ApplyResult | None) -> RequestCollision:
    return RequestCollision(
        f"request_id {request_id!r} was admitted for a different command"
        " (fingerprint mismatch): reuse an id only for an exact retry",
        original=original,
    )


def precondition_reason(oracle: Oracle, expect: Mapping[str, int]) -> Rejection | None:
    """The ss0 check: did the entity move since the caller read it?

    Revisions move at commit, so the gate reads the revision from before this input. A
    term_run_time kill inside this input's own batch does not refuse it: one input shares one
    increment (ss0, DL-90). A deadline due strictly earlier fires as its own input first, and a
    command composed against the pre-kill revision is refused (DL-232)."""
    for key, want in expect.items():
        actual = oracle.store.revision(key)
        if actual != want:
            return Rejection(
                "precondition_failed",
                f"precondition failed: {key} is at revision {actual}, not the {want}"
                " this command was composed against",
            )
    return None


def stale_reason(oracle: Oracle, ev: Event) -> Rejection | None:
    """The runner-design ss4 stale-completion gate, as a pure function of state (S3).

    It guards only engine-made completions: one whose run has moved on, or whose row is not
    live (a terminal status, or one an operator injected such as INACTIVE, DL-235), reports a
    run that has ended. Every verdict is stored as `stale_completion`; no socket answers
    one."""
    job = ev.job()
    if job is None:
        return None
    rt = oracle.store.job.get(job)
    if rt is None or rt.run_number != ev.payload.get("run_number"):
        return Rejection("stale_completion", "run_number mismatch")
    if rt.status in TERMINAL:
        return Rejection("stale_completion", "job already terminal")
    if rt.status not in LIVE:
        return Rejection("stale_completion", f"job not live: {rt.status}")
    return None


#: What a decided input implies for one run: start it, or stop it (runner-design ss4).
type DispatchKind = Literal["SPAWN", "KILL"]


@dataclass(frozen=True)
class DecidedStart:
    """A start the engine decided in one batch: run `run` of `job`, begun by the job's status
    entry at `position` among that job's status entries in the batch (DL-551)."""

    job: str
    run: int
    position: int


@dataclass(frozen=True)
class RunFold:
    """What one batch's trace did to runs (`fold_runs`): the starts it decided whose run it did
    not end, in the order it made them, and the runs it ended (DL-551)."""

    starts: tuple[DecidedStart, ...] = ()
    ended: frozenset[tuple[str, int]] = frozenset()


def fold_runs(entries: Iterable[TraceEntry], runs: Mapping[str, int]) -> RunFold:
    """Which runs one batch began and ended, read from its trace `entries` in order, with
    `runs` each job's run number before the batch. It is the only reader of whether a run began
    or ended in an input (DL-551).

    Per job the fold keeps the current run. A status entry that carries a number sets it: the
    engine's `->STARTING` or a bypass's `->SUCCESS` (DL-537). A numbered `->STARTING` opens a
    start of that run. An entry that takes the job out of STARTING and RUNNING ends the current
    run: it closes the run's start if this batch opened one, and reports the run as ended. A
    move between STARTING and RUNNING closes nothing. An injected STARTING carries no number and
    opens nothing (DL-550). Markers are not status entries."""
    current = dict(runs)
    seen: dict[str, int] = {}
    opened: dict[tuple[str, int], DecidedStart] = {}
    ended: set[tuple[str, int]] = set()
    for entry in entries:
        old, arrow, new = entry.transition.partition("->")
        if not arrow:
            continue
        job = entry.job
        position = seen.get(job, 0)
        seen[job] = position + 1
        if entry.run_number is not None:
            current[job] = entry.run_number
            if new == "STARTING":
                opened[(job, entry.run_number)] = DecidedStart(job, entry.run_number, position)
        if old in LIVE and new not in LIVE:
            run = (job, current.get(job, 0))
            opened.pop(run, None)
            ended.add(run)
    return RunFold(tuple(opened.values()), frozenset(ended))


def dispatch_plan(
    emitted: Sequence[Event],
    *,
    dispatched: Mapping[str, int],
    live: Mapping[str, int],
    dispatchable: frozenset[str],
    starts: Collection[DecidedStart],
    origins: dict[tuple[DispatchKind, str, int], int] | None = None,
) -> list[tuple[DispatchKind, str, int]]:
    """The starts and kills one applied input implies, in emitted order: `(kind, job, run)`.

    A pure function of what the oracle emitted, the batch's surviving starts (`starts`, read by
    `fold_runs`) and what the shell holds, so replay derives the starts a live engine
    dispatched (`runner_journal.replay_inputs`). Each status write gives one trace entry and one
    emitted STATUS of its job, in the same order, so an emitted STARTING is a start's own event
    when it stands at the start's position among the job's emitted STATUS events. Only such an
    event plans a start (DL-551): an injected STARTING writes no numbered entry, and vendor
    parity launches nothing (DL-550); a start whose run the batch ended is not in `starts`. The
    ghost-run gate (the start's run past `dispatched[job]`) stays beside it, so a run is planned
    at most once (DL-234). Starts come in the order the batch made them, and kills at their
    emitted positions. A terminal status for a job with no live run plans no kill. Alarms, boxes,
    pseudo-entries and job types with no adapter plan nothing.

    One call plans each `(kind, job, run)` once (DL-232): two terminal transitions of one live
    run in one batch, such as a deadline firing inside a `CHANGE_STATUS SUCCESS` batch, plan one
    kill. `spawn_superseded` is still asked when a start is dispatched."""
    begun = {(start.job, start.position): start.run for start in starts}
    seen: dict[str | None, int] = {}
    plan: list[tuple[DispatchKind, str, int]] = []
    for index, ev in enumerate(emitted):
        if ev.kind != "STATUS":
            continue
        job = ev.job()
        position = seen.get(job, 0)
        seen[job] = position + 1
        if job is None or job not in dispatchable:
            continue
        status = ev.payload.get("status")
        item: tuple[DispatchKind, str, int] | None = None
        run = begun.get((job, position))
        if status == "STARTING" and run is not None and run > dispatched.get(job, 0):
            item = ("SPAWN", job, run)
        elif status in TERMINAL and job in live:
            item = ("KILL", job, live[job])
        if item is not None and item not in plan:
            plan.append(item)
            if origins is not None:
                origins[item] = index
    return plan


def spawn_superseded(row: JobRuntime | None, run_number: int) -> str | None:
    """Why run `run_number` must not start now, or None.

    The test is the exact desired state, not a run-number comparison alone: KILLJOB does not
    advance `run_number`, so a start for run N decided in the batch that then TERMINATED run N
    is not wanted. An injected INACTIVE sets the run aside without ending it (DL-232)."""
    if row is None:
        return "the job has no runtime row"
    if row.status in TERMINAL:
        return f"the job is already {row.status}"
    if row.status not in LIVE:
        return f"the job is {row.status}: the run is no longer desired running"
    if row.run_number != run_number:
        return f"the job is at run {row.run_number}, not {run_number}"
    return None


@dataclass
class Applied:
    """The outcome of applying one admitted attempt: what to record and what the shell
    dispatches."""

    result: ApplyResult
    emitted: list[Event] = field(default_factory=list)
    kill_emissions: frozenset[int] = frozenset()
    command_start: int | None = None
    #: the starts the batch decided and did not end (`fold_runs`), the only starts
    #: `dispatch_plan` plans, live and replayed alike (DL-551)
    starts: tuple[DecidedStart, ...] = ()
    #: the runs the batch ended, whose waiting starts are retired (DL-551)
    ended: frozenset[tuple[str, int]] = frozenset()
    #: The terminal plan a clear actually fed after its ordinary time half.
    clear_completed: str | None = None
    prepared_start: PreparedStart | None = None


def apply_attempt(
    oracle: Oracle,
    attempt: Attempt,
    *,
    decided: ApplyResult | None = None,
    forced: Rejection | None = None,
    start_preflight: PreparedStart | ScheduleFault | None = None,
    disposable: bool = False,
    decisions: tuple[ScheduleFault, ...] = (),
) -> Applied:
    """Steps 5-7 for one admitted attempt, live or replayed.

    Live and replay share this function. `decided` is a durable decision from the log and wins
    over the gate. The runs the batch's trace begins and ends are read here once, for both, from
    the run numbers before the batch (`fold_runs`, DL-551).

    `forced` is a quarantine (`quarantine_verdict`): the attempt is rejected without the gate
    and only the time half applies. Unlike `decided`, it carries no revisions; the result takes
    the batch's. `start_preflight` is the successful verdict or refusal from the disposable
    scheduled-start calculation. A receipt controls replay (DL-596).
    """
    ev = attempt.event()
    rejection: Rejection | None = None
    clear_completed: str | None = None
    stop_owner: ProtectedRun | None = None
    prepared_start: PreparedStart | None = None
    decision: Literal["applied", "rejected"]
    traced = oracle.trace_length()
    runs = {job: row.run_number for job, row in oracle.store.job.items()}
    receipts = None if decided is None else decided.schedule_faults
    release = None if decided is None else decided.schedule_release
    if (
        decided is not None
        and release is not None
        and (attempt.kind != "CLEAR_SCHEDULE_FAULT" or decided.decision != "applied")
    ):
        raise StatechartError("schedule release receipt names the wrong decision")
    with oracle.batch(
        attempt.at,
        schedule_faults=receipts,
        stop_protection=attempt.protected_runs,
        decisions=decisions,
    ) as batch:
        if decided is not None:
            decision = decided.decision
        elif forced is not None:
            rejection, decision = forced, "rejected"
        else:
            rejection = _gate(oracle, attempt, ev)  # step 6
            decision = "rejected" if rejection is not None else "applied"
        if decision == "applied":
            schedule = attempt.schedule
            if isinstance(schedule, ScheduleResume):
                oracle.resume_schedules(schedule)
            elif isinstance(schedule, ScheduleTick):
                assert ev is not None
                prepared_start = batch.scheduled_start(
                    ev, schedule, preflight=start_preflight, disposable=disposable
                )
            elif ev is not None and ev.kind == "CLEAR_SCHEDULE_FAULT":
                job = str(ev.payload["job"])
                if decided is None:
                    result = oracle.qualify_schedule_release(job, attempt.at)
                    if isinstance(result, (CalendarEvaluationRefused, StartCalculationRefused)):
                        rejection = Rejection("schedule_fault_unresolved", str(result))
                    elif result is None:
                        rejection = Rejection(
                            "schedule_not_halted", f"job {job!r} has no schedule fault"
                        )
                    else:
                        release = result
                if rejection is not None:
                    decision = "rejected"
                else:
                    if release is None:
                        raise StatechartError("applied clear has no release receipt")
                    if (terminal := attempt.clear_terminal) is not None:
                        status = Event(
                            at=attempt.at,
                            kind="STATUS",
                            source="reconcile",
                            payload=terminal.payload,
                        )
                        if stale_reason(oracle, status) is None:
                            batch.feed(status)
                            clear_completed = terminal.attempt
                    oracle.release_schedule(job, attempt.at, release)
            elif ev is not None:
                if ev.kind == "KILLJOB" and (kill_job := ev.job()) is not None:
                    stop_owner = oracle.store.stop_owner(kill_job, attempt.protected_runs)
                batch.feed(ev)
        elif isinstance(tick := attempt.schedule, ScheduleTick):
            code = decided.code if decided is not None else (rejection.code if rejection else None)
            if code == "engine_apply_faulted":
                # The catalog-wide item cap refused this start. Its time half must still leave
                # the exact occurrence available to settle, on both dry runs and replay.
                if _gate(oracle, attempt, ev) is not None:
                    raise StatechartError("quarantined tick does not own the occurrence")
                oracle.consume_schedule_tick(tick)
                oracle.rearm_schedule(tick.job, tick.occurrence)
        paid = (
            attempt.terminal_step.attempt if attempt.terminal_step is not None else clear_completed
        )
        if paid is not None:
            batch.terminal_paid(paid)
    calculations = oracle.schedule_calculations
    calculations.check_receipts()
    if (
        not disposable
        and decided is None
        and decisions != tuple(f for f in calculations.faults if f.site.operation == "decision")
    ):
        raise StatechartError("live start decisions differ from their qualification")
    stop_noop = (
        None
        if stop_owner is None
        else StopNoop(owner=stop_owner, revision=oracle.store.revision(f"job:{stop_owner.job}"))
    )
    if decided is not None and decided.stop_noop != stop_noop:
        raise StatechartError("replay diverged on the first stop disposition")
    if decided is not None and decided.revisions != batch.revisions:
        # concurrency-model ss7's mixed-build hazard: identical inputs deriving different
        # revisions mean this build is not the state machine that wrote the log
        raise EngineError(
            f"replay diverged at index {attempt.index}: the log records revisions"
            f" {decided.revisions} and this build derives {batch.revisions}"
        )
    if decided is not None and decided.schedule_settlements != batch.schedule_settlements:
        raise EngineError(f"replay diverged at index {attempt.index}: schedule settlement changed")
    fold = fold_runs(oracle.trace_since(traced)[1], runs)
    return Applied(
        result=decided
        or ApplyResult(
            index=attempt.index,
            request_id=attempt.request_id,
            decision=decision,
            reason=None if rejection is None else rejection.reason,
            code=None if rejection is None else rejection.code,
            revisions=batch.revisions,
            schedule_settlements=batch.schedule_settlements,
            schedule_faults=tuple(oracle.schedule_calculations.faults),
            schedule_release=release,
            stop_noop=stop_noop,
        ),
        emitted=batch.emitted,
        kill_emissions=batch.kill_emissions,
        command_start=batch.command_start,
        starts=fold.starts,
        ended=fold.ended,
        clear_completed=clear_completed,
        prepared_start=prepared_start,
    )


def trial_apply(
    oracle: Oracle,
    attempt: Attempt,
    *,
    forced: Rejection | None = None,
) -> Applied | Exception:
    """`apply_attempt` on a fresh fork of `oracle`, which it leaves alone: the result, or the
    exception the apply raised. A `StatechartError` propagates: it is an assertion failure, and
    the tier stops before any durable write (docs/statechart-engine.md §5)."""
    decisions: list[ScheduleFault] = []
    tick_fault: ScheduleFault | None = None
    try:
        while True:
            try:
                return apply_attempt(
                    oracle.fork(),
                    attempt,
                    forced=forced,
                    disposable=True,
                    decisions=tuple(decisions),
                    start_preflight=tick_fault,
                )
            except DiscardedDecision as found:
                decisions.append(found.fault)
            except DiscardedScheduledStart as refused:
                tick_fault = refused.fault
    except StatechartError:
        raise
    except Exception as exc:  # noqa: BLE001 -- the caller classifies every fault
        return exc


def quarantine_verdict(oracle: Oracle, attempt: Attempt, cause: Exception) -> Rejection | Exception:
    """What to do with an attempt whose apply raised `cause` on a fork (concurrency-model ss4):
    the rejection that quarantines it, or the exception its time half raises alone.

    The time half runs alone on a second fresh fork, under the rejection, because the batch
    commits both halves and a commit-time check can trip on either. An attempt with no verb is
    all time half and is never quarantined. The live engine stops before the append on an
    exception (`TimeHalfStop`)."""
    if attempt.verbless:
        return cause
    rejection = Rejection(
        "engine_apply_faulted",
        f"quarantined: applying {describe_input(attempt)} at {attempt.at.isoformat()}"
        f" raised {type(cause).__name__}: {cause}. Its time half applied and the"
        " input did not",
    )
    alone = trial_apply(oracle, attempt, forced=rejection)
    return alone if isinstance(alone, Exception) else rejection


class TimeHalfFault(Exception):
    """`classify_fault`'s stop: the time half raised `cause` alone, after the whole apply raised
    `full`. The live engine turns it into `TimeHalfStop`."""

    def __init__(self, cause: Exception, full: Exception) -> None:
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.cause = cause
        self.full = full


def classify_fault(oracle: Oracle, attempt: Attempt) -> Applied | tuple[Rejection, Exception]:
    """DL-320's rule for one attempt, applied on fresh forks of `oracle` (concurrency-model
    ss4).

    - A successful trial supplies its prepared start and positioned job faults.
    - It raises and the time half applies alone: the rejection that
      quarantines the attempt, with the fault the whole apply met.
    - The time half raises too: `TimeHalfFault`.

    Engine-made inputs can be quarantined. A control input has its own refusal path."""
    full = trial_apply(oracle, attempt)
    if isinstance(full, Applied):
        return full
    if attempt.schedule is not None and not (
        isinstance(attempt.schedule, ScheduleTick)
        and isinstance(full, CascadeDepthError)
        and full.jobs is not None
        and full.job == attempt.schedule.job
    ):
        raise full
    verdict = quarantine_verdict(oracle, attempt, full)
    if isinstance(verdict, Exception):
        raise TimeHalfFault(verdict, full)
    return verdict, full


def _whole_input_note(cause: Exception, full: Exception | None) -> str | None:
    """What the whole input's apply raised, as a time-half stop's context; None when there is
    none or it matches `cause`."""
    if full is None or (type(full), str(full)) == (type(cause), str(cause)):
        return None
    return f"applying the whole input raised {type(full).__name__}: {full}"


def describe_input(attempt: Attempt) -> str:
    """An input as an operator reads it: kind, job and run named, and source."""
    if attempt.kind is not None:
        what = attempt.kind
        job = attempt.payload.get("job")
        if job is not None:
            what += f" for job {job}"
        run = attempt.payload.get("run_number")
        if run is not None:
            what += f" run {run}"
    else:
        what = "time observation"
    return what if attempt.source is None else f"{what} from {attempt.source}"


def _gate(oracle: Oracle, attempt: Attempt, ev: Event | None) -> Rejection | None:
    if attempt.expect is not None:
        rejection = precondition_reason(oracle, attempt.expect)
        if rejection is not None:
            return rejection  # ss0, and it outranks everything below
    if isinstance(tick := attempt.schedule, ScheduleTick):
        row = oracle.store.job.get(tick.job)
        if (
            row is None
            or row.status in LIVE_OR_QUEUED
            or row.schedule is None
            or row.schedule.halt is not None
            or row.schedule.pending != tick.occurrence
        ):
            return Rejection(
                "stale_occurrence", "scheduled occurrence no longer belongs to the job"
            )
        if row.state_rev != tick.revision:
            return precondition_reason(oracle, {oracle.store.job_key(tick.job): tick.revision})
    if ev is not None and ev.kind in ("STARTJOB", "FORCE_STARTJOB"):
        name = ev.payload.get("job")
        row = oracle.store.job.get(name) if isinstance(name, str) else None
        if row is not None and row.schedule_halt is not None:
            return Rejection("schedule_halted", f"job {name!r} has a schedule halt")
    if ev is None or ev.kind != "STATUS" or attempt.source not in COMPLETION_SOURCES:
        # CHANGE_STATUS parity: an external event is never gated, and an engine-made input
        # that is not a completion (a follow-up's hold) reports no run's end
        return None
    return stale_reason(oracle, ev)
