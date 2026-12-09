"""Durable job schedule state and the facts admitted by the engine."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dsl41.job_chart_events import StartVerdict
from dsl41.ir import CatalogIR
from dsl41.job_timer import CalendarEvaluationRefused, JobTimer, TimerSpec, resolve_zone
from dsl41.semantics import SemanticSwitches
from dsl41.state_machine import StatechartError


class _Fact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Occurrence(_Fact):
    due: datetime
    token: Annotated[int, Field(strict=True, gt=0)]


type DecisionFlag = Literal[
    "explicit", "scheduled", "force", "stale", "rescan", "decided", "keep_stopped"
]
START_FLAGS: tuple[DecisionFlag, ...] = (
    "explicit",
    "scheduled",
    "force",
    "stale",
    "rescan",
    "decided",
)

type DecisionKind = Literal["start", "readmit", "member_window"]

type StartPhase = Literal["verdict", "condition", "window", "admission", "apply"]


class DecisionContext(_Fact):
    flags: tuple[DecisionFlag, ...]
    ancestry: tuple[tuple[str, str], ...]
    cause: str = ""
    source: str | None = None


class ScheduleOperation(_Fact):
    job: str
    operation: Literal["rearm", "busy", "downtime", "swap", "probe", "start", "decision"]
    boundary: datetime
    inclusive: bool
    through: datetime | None = None
    occurrence: Occurrence | None = None
    probe_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)

    start_phase: StartPhase | None = Field(default=None, exclude_if=lambda value: value is None)

    decision_kind: DecisionKind | None = Field(default=None, exclude_if=lambda value: value is None)
    decision_index: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    decision_context: DecisionContext | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    apply_verdict: StartVerdict | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _check_interval(self) -> ScheduleOperation:
        if (self.operation in ("busy", "downtime", "swap")) != (self.through is not None):
            raise ValueError("schedule settlement requires an interval")
        if self.through is not None and self.through < self.boundary:
            raise ValueError("schedule settlement ends before its boundary")
        if (self.operation == "probe") != (self.probe_at is not None):
            raise ValueError("schedule probe requires its observation instant")
        if (self.operation in ("start", "decision")) != (self.start_phase is not None):
            raise ValueError("scheduled start requires its calculation phase")
        if self.operation == "decision":
            context = self.decision_context
            if context is not None:
                allowed = ("keep_stopped",) if self.decision_kind == "readmit" else START_FLAGS
                if tuple(flag for flag in allowed if flag in context.flags) != context.flags:
                    raise ValueError("job decision flags disagree with its kind")
            if (
                self.decision_index is None
                or self.decision_kind is None
                or self.inclusive
                or self.occurrence is not None
                or self.start_phase == "apply"
                or (self.decision_kind == "member_window") != (self.decision_context is None)
                or (self.decision_kind == "member_window" and self.start_phase != "window")
                or (self.decision_kind == "readmit" and self.start_phase != "admission")
            ):
                raise ValueError("job decision requires its own position, kind and phase")
        elif (
            self.decision_index is not None
            or self.decision_kind is not None
            or self.decision_context is not None
        ):
            raise ValueError("unexpected job decision position or kind")
        if self.operation == "start" and (
            self.occurrence is None or self.occurrence.due != self.boundary or self.inclusive
        ):
            raise ValueError("scheduled start fault requires its consumed occurrence")
        if (self.start_phase == "apply") != (self.apply_verdict is not None):
            raise ValueError("start application requires its selected verdict")
        return self


class ScheduleFault(_Fact):
    site: ScheduleOperation
    position: Annotated[int, Field(strict=True, gt=0)]
    cause: str

    def alert(self) -> str:
        site = self.site
        if site.operation == "decision":
            return (
                f"dsl41: job {site.job} halted: {site.decision_kind} decision "
                f"({site.start_phase}) at {site.boundary.isoformat()}: {self.cause}"
            )
        if site.probe_at is not None:
            window = f"at {site.probe_at.isoformat()}"
        elif site.through is not None:
            start = "[" if site.inclusive else "("
            window = f"{start}{site.boundary.isoformat()}, {site.through.isoformat()}]"
        elif site.occurrence is not None:
            window = f"slot {site.occurrence.due.isoformat()} (token {site.occurrence.token})"
        else:
            window = f"boundary {site.boundary.isoformat()}"
        return f"dsl41: job {site.job} halted: schedule {site.operation} {window}: {self.cause}"


class ScheduleRelease(_Fact):
    fault: ScheduleFault
    boundary: datetime
    due: datetime | None

    @model_validator(mode="after")
    def _check_release(self) -> ScheduleRelease:
        if self.boundary < self.fault.site.boundary:
            raise ValueError("schedule release precedes the fault boundary")
        if self.due is not None and self.due <= self.boundary:
            raise ValueError("schedule release must name a strictly future slot")
        return self


class ScheduleAbort(StatechartError):
    """An unexpected calculator fault bypasses the ordinary admission classifiers."""

    def __init__(self, original: Exception) -> None:
        super().__init__(str(original))
        self.original = original


class StartCalculationRefused(Exception):
    def __init__(self, phase: StartPhase, original: Exception) -> None:
        super().__init__(f"{type(original).__name__}: {original}")
        self.phase = phase


class DiscardedDecision(StatechartError):
    """A fresh fork will skip this decision at its position in the cascade."""

    def __init__(self, fault: ScheduleFault) -> None:
        super().__init__(fault.cause)
        self.fault = fault


class DiscardedScheduledStart(StatechartError):
    """The scheduled start trial must be discarded before its fault can be applied."""

    def __init__(self, fault: ScheduleFault) -> None:
        super().__init__(fault.cause)
        self.fault = fault


@dataclass(frozen=True)
class StartInputs:
    """The read and calculation boundary of one job's start qualification (DL-596)."""

    job: str | None = None
    retry: StartPhase | None = None

    def calculate[T](self, phase: StartPhase, calculate: Callable[[], T]) -> T:
        if self.job is None:
            return calculate()
        try:
            return calculate()
        except (StatechartError, StartCalculationRefused):
            raise
        except (AssertionError, MemoryError, RecursionError) as exc:
            raise ScheduleAbort(exc) from exc
        except Exception as exc:
            raise StartCalculationRefused(phase, exc) from exc

    def read[T](self, read: Callable[[], T]) -> T:
        if self.job is None:
            return read()
        try:
            return read()
        except StatechartError:
            raise
        except Exception as exc:
            raise ScheduleAbort(exc) from exc


ORDINARY_START = StartInputs()


class ScheduleCalculations:
    """Evaluate one record's recurrence work, or apply its exact stored refusals."""

    def __init__(
        self,
        replaying: tuple[ScheduleFault, ...] | None = None,
        *,
        decisions: tuple[ScheduleFault, ...] | None = None,
    ) -> None:
        self.owns_decisions = decisions is not None
        self._decisions = {fault.site.decision_index: fault for fault in decisions or ()}
        self._decision_index = 0
        self._expected = None if replaying is None else deque(replaying)
        self._position = 0
        self.faults: list[ScheduleFault] = []

    def evaluate[T](self, site: ScheduleOperation, calculate: Callable[[], T]) -> T | ScheduleFault:
        self._position += 1
        expected = self._expected
        if expected and expected[0].position <= self._position:
            fault = expected.popleft()
            if fault.position != self._position or fault.site != site:
                raise StatechartError(f"schedule fault receipt does not match {site!r}")
        else:
            try:
                return calculate()
            except CalendarEvaluationRefused as exc:
                if expected is not None:
                    raise StatechartError(f"schedule refusal has no receipt for {site!r}") from exc
                fault = ScheduleFault(site=site, position=self._position, cause=str(exc))
            except StatechartError:
                raise
            except Exception as exc:
                raise ScheduleAbort(exc) from exc
        self.faults.append(fault)
        return fault

    @staticmethod
    def _start_site(
        tick: ScheduleTick, phase: StartPhase | None, verdict: StartVerdict | None
    ) -> ScheduleOperation:
        return ScheduleOperation(
            job=tick.job,
            operation="start",
            boundary=tick.occurrence.due,
            inclusive=False,
            occurrence=tick.occurrence,
            start_phase=phase,
            apply_verdict=verdict,
        )

    @property
    def next_position(self) -> int:
        return self._position + 1

    def new_start_fault(
        self,
        tick: ScheduleTick,
        error: StartCalculationRefused,
        position: int,
        verdict: StartVerdict | None = None,
    ) -> ScheduleFault:
        site = self._start_site(tick, error.phase, verdict)
        if self._expected is not None:
            raise StatechartError(f"scheduled start refusal has no receipt for {site!r}") from error
        return ScheduleFault(site=site, position=position, cause=str(error))

    def take_start_fault(
        self, tick: ScheduleTick, *, preflight: ScheduleFault | None = None
    ) -> ScheduleFault | None:
        expected = self._expected
        fault = preflight
        if expected and expected[0].site.operation == "start":
            fault = expected.popleft()
        if fault is None:
            return None
        if fault.position != self._position + 1 or fault.site != self._start_site(
            tick, fault.site.start_phase, fault.site.apply_verdict
        ):
            raise StatechartError(f"scheduled start fault receipt does not match {tick!r}")
        self._position += 1
        self.faults.append(fault)
        return fault

    def decision[T](
        self,
        job: str,
        at: datetime,
        kind: DecisionKind,
        calculate: Callable[[], T],
        context: Callable[[], DecisionContext] | None,
    ) -> T | ScheduleFault:
        self._decision_index += 1
        index = self._decision_index
        expected = self._expected
        fault = self._decisions.get(index)
        if expected and expected[0].site.decision_index == index:
            fault = expected.popleft()
        if fault is None:
            try:
                return calculate()
            except StartCalculationRefused as error:
                if expected is not None:
                    raise StatechartError(f"{job}: job decision has no receipt") from error
                site = ScheduleOperation(
                    job=job,
                    operation="decision",
                    boundary=at,
                    inclusive=False,
                    decision_kind=kind,
                    decision_context=context() if context is not None else None,
                    decision_index=index,
                    start_phase=error.phase,
                )
                raise DiscardedDecision(
                    ScheduleFault(site=site, position=self.next_position, cause=str(error))
                ) from error
        if (
            fault.position != self.next_position
            or fault.site.job != job
            or fault.site.boundary != at
            or fault.site.decision_context != (context() if context is not None else None)
            or fault.site.decision_kind != kind
        ):
            raise StatechartError(f"{job}: job decision receipt does not match decision {index}")
        self._position += 1
        self.faults.append(fault)
        return fault

    def check_receipts(self) -> None:
        if self._expected:
            raise StatechartError(f"unused schedule fault receipt for {self._expected[0].site!r}")


def fault_payload(faults: Sequence[ScheduleFault]) -> dict[str, Any]:
    if not faults:
        return {}
    return {
        "schedule_halts": [fault.site.job for fault in faults],
        "schedule_faults": [fault.model_dump(mode="json") for fault in faults],
    }


def read_faults(body: Mapping[str, Any]) -> tuple[ScheduleFault, ...]:
    faults = tuple(ScheduleFault.model_validate(item) for item in body.get("schedule_faults", ()))
    if [fault.site.job for fault in faults] != body.get("schedule_halts", []):
        raise ValueError("schedule halt finding has no matching fault receipt")
    return faults


class ScheduleState(_Fact):
    boundary: datetime
    inclusive: bool = False
    pending: Occurrence | None = None
    halt: ScheduleFault | None = None

    @property
    def due(self) -> datetime | None:
        return None if self.pending is None else self.pending.due

    @model_validator(mode="after")
    def _check_pending(self) -> ScheduleState:
        if self.halt is not None and (self.halt.site.boundary, self.halt.site.inclusive) != (
            self.boundary,
            self.inclusive,
        ):
            raise ValueError("schedule halt disagrees with its settled boundary")
        if self.pending is not None and (
            self.halt is not None
            or self.pending.due < self.boundary
            or (self.pending.due == self.boundary and not self.inclusive)
        ):
            raise ValueError("pending occurrence disagrees with its schedule boundary or halt")
        return self


class ScheduleTick(_Fact):
    action: Literal["tick"] = "tick"
    job: str
    occurrence: Occurrence
    revision: Annotated[int, Field(strict=True, ge=0)]


class ScheduleProbeRefusal(_Fact):
    job: str
    at: datetime
    cause: str

    def refuse(self) -> None:
        raise CalendarEvaluationRefused(self.cause)


class ScheduleResume(_Fact):
    action: Literal["resume"] = "resume"
    opening: datetime
    admission_floor: datetime
    floor: datetime
    genesis: bool = False
    configuration: Annotated[int, Field(strict=True, gt=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    probes: tuple[ScheduleProbeRefusal, ...] = Field(default=(), exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _check_floor(self) -> ScheduleResume:
        if not self.opening <= self.admission_floor <= self.floor:
            raise ValueError("RESUME admission floor lies outside its opening and downtime floor")
        if self.genesis and self.floor != self.opening:
            raise ValueError("genesis RESUME floor must equal its opening")
        if self.probes and (self.genesis or self.configuration is None):
            raise ValueError("schedule probes require an accepted configuration on RESUME")
        if len({probe.job for probe in self.probes}) != len(self.probes):
            raise ValueError("RESUME names two probes for one job")
        if any(probe.at > self.floor for probe in self.probes):
            raise ValueError("schedule probe is later than the RESUME floor")
        return self


ScheduleInput = Annotated[ScheduleTick | ScheduleResume, Field(discriminator="action")]


class ScheduleSettlement(_Fact):
    job: str
    reason: Literal["busy", "downtime", "swap"]
    count: Annotated[int, Field(strict=True, gt=0)]
    first: datetime
    last: datetime


def capture_specs(
    catalog: CatalogIR,
    *,
    semantics: SemanticSwitches,
    default_tz: str | None,
    tz_aliases: Mapping[str, str] | None,
) -> dict[str, TimerSpec]:
    base = resolve_zone(default_tz, "--timezone", tz_aliases) if default_tz else None
    return {
        name: spec
        for name in catalog.jobs
        if (
            spec := TimerSpec.capture(
                catalog, name, semantics=semantics, aliases=tz_aliases, base_tz=base
            )
        )
        is not None
    }


def settle(
    state: ScheduleState,
    spec: TimerSpec,
    through: datetime,
    *,
    job: str,
    reason: Literal["busy", "downtime", "swap"],
) -> tuple[ScheduleState, ScheduleSettlement | None]:
    count, first, last = JobTimer(spec).count(state.boundary, through, inclusive=state.inclusive)
    settled = ScheduleState(boundary=through)
    if first is None or last is None:
        return settled, None
    return settled, ScheduleSettlement(job=job, reason=reason, count=count, first=first, last=last)
