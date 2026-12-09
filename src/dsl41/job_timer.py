"""A job's recurrence on naive UTC (runner-design §5, DL-590, SEM-31 to SEM-39).

A timer reads an immutable snapshot of its trigger. Absent days_of_week means every
day (PENDING: E10). The job's zone takes precedence over the run's base zone, which
defaults to UTC (DL-155). Extended calendars generate days as a lookup reaches them (DL-57).

For a one-hour shift at 02:00 local, the vendor rules (DL-260) use the second pass
of the repeated hour for start_times and both passes for start_mins. The first
start_times entry in the missing hour ticks in the first minute after the gap,
with its minute read as seconds. The missing hour contributes zero start_mins ticks.
The fold0 switch value, other shift shapes and calendar row times use PEP 495 fold=0.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal, cast
from zoneinfo import ZoneInfo

from dsl41.autocal import (
    CalendarRuleError,
    CompiledCalendar,
    ReplacementWalkExhausted,
    compile_calendar,
    standard_rows,
)
from dsl41.ir import CalendarIR, CatalogIR
from dsl41.semantics import DEFAULTS, SemanticSwitches, WekrFirstWeek
from dsl41.timezones import (
    DstStartTimes,
    resolve_timezone,
    start_mins_instants,
    start_time_instants,
    to_local,
    to_utc,
)

_DAY_CODES = ("mo", "tu", "we", "th", "fr", "sa", "su")
_EXTENDED_SCAN_DAYS = 60 * 366  # the autocal dormancy ceiling (DL-57)

type _Zone = ZoneInfo | timezone
type _Times = tuple[tuple[int, int], ...]
type _Rows = dict[date, frozenset[tuple[int, int]]]


class JobTimerError(RuntimeError):
    """A trigger whose calendar or timezone cannot be read (DL-56, DL-57, SEM-35)."""


class CalendarEvaluationRefused(JobTimerError):
    """An accepted calendar's bounded replacement walk found no eligible day (SEM-38)."""


def eligible_weekdays(days: Sequence[str] | None) -> frozenset[int]:
    """Normalize the SEM-31 weekday source, with Monday numbered zero."""
    if days is None or "all" in days:
        return frozenset(range(7))
    return frozenset(i for i, code in enumerate(_DAY_CODES) if code in days)


def read_day_source(
    calendar: CalendarIR, catalog: CatalogIR, semantics: SemanticSwitches | None
) -> _Rows | CompiledCalendar:
    """Read the same calendar input for scheduling and the day-granular preflight probe."""
    if calendar.kind == "extended":
        return compile_calendar(calendar, catalog, semantics)
    return standard_rows(calendar)


def next_eligible_day(
    run: frozenset[date] | CompiledCalendar,
    exclude: frozenset[date] | CompiledCalendar | None,
    anchor: date,
) -> date | None:
    """Earliest run-source day at or after `anchor` surviving exclusion (DL-57). Two years of
    exclusions reads as never-fires: a probe bound, not a semantics claim."""

    def excluded(day: date) -> bool:
        if exclude is None:
            return False
        if isinstance(exclude, CompiledCalendar):
            return day in exclude.days_between(day, day)
        return day in exclude

    if isinstance(run, frozenset):
        for day in sorted(run):
            if day >= anchor and not excluded(day):
                return day
        return None
    cur = anchor
    for _ in range(732):
        hit = run.first_on_or_after(cur)
        if hit is None:
            return None
        if not excluded(hit):
            return hit
        cur = hit + timedelta(days=1)
    return None


def resolve_zone(name: str, owner: str, aliases: Mapping[str, str] | None) -> _Zone:
    """Resolve an immutable SEM-35 zone or report an unresolved name."""
    resolved = resolve_timezone(name, aliases)
    if resolved is None:
        raise JobTimerError(
            f"{owner}: timezone {name!r} is not resolvable (SEM-35: zoneinfo,"
            " the --timezone-map table, or a POSIX fixed offset)"
        )
    return cast("_Zone", resolved.tz)


@dataclass(frozen=True)
class _ExtendedDays:
    """Comparable calendar inputs and the deterministic generator they define.

    Autocal's compiled predicates are closures. Equality uses the parsed dependency
    values and normalized rule text. The name keeps the provenance of lookup refusals.
    """

    name: str
    rules: frozenset[str]
    workdays: frozenset[int]
    holidays: frozenset[date]
    periods: tuple[tuple[date, date], ...]
    non_workday: str | None
    holiday: str | None
    adjust: int
    wekr_first_week: WekrFirstWeek
    compiled: CompiledCalendar = field(compare=False, repr=False)


type _DaySource = frozenset[date] | _ExtendedDays | None


def _read_calendar(
    catalog: CatalogIR, job: str, role: str, ref: str, semantics: SemanticSwitches
) -> _Rows | _ExtendedDays:
    calendar = catalog.calendars.get(ref)
    if calendar is None:
        raise JobTimerError(f"{job}: {role} {ref!r} has no calendar definition in the loaded set")
    try:
        source = read_day_source(calendar, catalog, semantics)
    except CalendarRuleError as exc:
        raise JobTimerError(f"{job}: {exc}") from exc
    if isinstance(source, CompiledCalendar):
        return _ExtendedDays(
            name=source.name,
            rules=frozenset(
                " ".join(rule.lower().split())
                for rule in ",".join(calendar.conditions).split(",")
                if rule.strip()
            ),
            workdays=source.ctx.workdays,
            holidays=source.ctx.holidays,
            periods=source.ctx.periods,
            non_workday=source.non_workday,
            holiday=source.holiday,
            adjust=source.adjust,
            wekr_first_week=source.ctx.wekr_first_week,
            compiled=source,
        )
    return source


@dataclass(frozen=True)
class TimerSpec:
    """The detached inputs from which a JobTimer derives a job's recurrence."""

    days: frozenset[int]
    times: _Times
    source: Literal["start_times", "start_mins", "calendar"]
    dst_start_times: DstStartTimes
    run_days: _DaySource
    exclude_days: _DaySource
    row_times: tuple[tuple[date, _Times], ...]
    tz: _Zone | None = field(compare=False, repr=False)
    _zone_key: str | timezone | None = field(init=False)

    def __post_init__(self) -> None:
        tz = self.tz
        key = str(tz).casefold() if isinstance(tz, ZoneInfo) else tz
        object.__setattr__(self, "_zone_key", key)

    @classmethod
    def capture(
        cls,
        catalog: CatalogIR,
        job: str,
        *,
        semantics: SemanticSwitches = DEFAULTS,
        aliases: Mapping[str, str] | None = None,
        base_tz: _Zone | None = None,
    ) -> TimerSpec | None:
        """Capture the trigger of `job`, or None when the job has no start source."""
        schedule = catalog.jobs[job].schedule
        if schedule is None:
            return None
        if schedule.start_times:
            source: Literal["start_times", "start_mins", "calendar"] = "start_times"
            times = tuple(sorted({(tick.hour, tick.minute) for tick in schedule.start_times}))
        elif schedule.start_mins:
            source = "start_mins"
            minutes = sorted(set(schedule.start_mins))
            times = tuple((hour, minute) for hour in range(24) for minute in minutes)
        elif schedule.run_calendar is not None:
            source = "calendar"
            times = ((0, 0),)  # extended calendar days have no row time (E11, DL-58)
        else:
            return None  # run_window and SLA are gates and alarms (SEM-33 and SEM-34)

        run_days: _DaySource = None
        row_times: tuple[tuple[date, _Times], ...] = ()
        if schedule.run_calendar is not None:
            run = _read_calendar(catalog, job, "run_calendar", schedule.run_calendar, semantics)
            if isinstance(run, _ExtendedDays):
                run_days = run
            else:
                run_days = frozenset(run)
                if source == "calendar":
                    row_times = tuple(
                        (day, tuple(sorted(ticks))) for day, ticks in sorted(run.items())
                    )

        exclude_days: _DaySource = None
        if schedule.exclude_calendar is not None:
            exclude = _read_calendar(
                catalog, job, "exclude_calendar", schedule.exclude_calendar, semantics
            )
            exclude_days = frozenset(exclude) if isinstance(exclude, dict) else exclude

        if schedule.days_of_week is not None and not schedule.days_of_week:  # pragma: no cover
            # Lowering rejects an empty days_of_week before the runner loads the catalog.
            raise JobTimerError(f"{job}: days_of_week is empty; nothing to schedule")
        zone = resolve_zone(schedule.timezone, job, aliases) if schedule.timezone else base_tz
        return cls(
            days=eligible_weekdays(schedule.days_of_week),
            times=times,
            source=source,
            dst_start_times=DEFAULTS.dst_start_times
            if source == "calendar"
            else semantics.dst_start_times,
            run_days=run_days,
            exclude_days=exclude_days,
            row_times=row_times,
            tz=zone,
        )


class _CalCache:
    """Read one generated calendar in 366-day windows (DL-57)."""

    def __init__(self, compiled: CompiledCalendar) -> None:
        self.compiled = compiled
        self._blocks: dict[int, frozenset[date]] = {}

    def contains(self, day: date) -> bool:
        block = day.toordinal() // 366
        if block not in self._blocks:
            lo = date.fromordinal(block * 366)
            try:
                self._blocks[block] = self.compiled.days_between(lo, lo + timedelta(days=365))
            except ReplacementWalkExhausted as exc:
                raise CalendarEvaluationRefused(str(exc)) from exc
        return day in self._blocks[block]


class JobTimer:
    """Find one job's occurrences from its spec (runner-design §5)."""

    def __init__(self, spec: TimerSpec) -> None:
        self._spec = spec
        run, exclude = spec.run_days, spec.exclude_days
        self._run_gen = _CalCache(run.compiled) if isinstance(run, _ExtendedDays) else None
        self._exclude_gen = (
            _CalCache(exclude.compiled) if isinstance(exclude, _ExtendedDays) else None
        )
        self._row_times = dict(spec.row_times)
        explicit: frozenset[date] = frozenset()
        if isinstance(run, frozenset):
            explicit |= run
        if isinstance(exclude, frozenset):
            explicit |= exclude
        if self._run_gen is not None and (bound := self._run_gen.compiled.bound) is not None:
            explicit |= {bound}
        self._last_date = max(explicit, default=None)

    @property
    def spec(self) -> TimerSpec:
        return self._spec

    def probe_calendar(self, at: datetime) -> None:
        """Qualify the same day-generation operation used by accepted preflight."""
        spec = self.spec
        run = spec.run_days.compiled if isinstance(spec.run_days, _ExtendedDays) else spec.run_days
        exclude = (
            spec.exclude_days.compiled
            if isinstance(spec.exclude_days, _ExtendedDays)
            else spec.exclude_days
        )
        anchor = to_local(at, spec.tz).date()
        try:
            if run is not None and (
                isinstance(run, CompiledCalendar) or isinstance(exclude, CompiledCalendar)
            ):
                next_eligible_day(run, exclude, anchor)
            elif run is None and isinstance(exclude, CompiledCalendar):
                exclude.days_between(anchor, anchor + timedelta(days=731))
        except ReplacementWalkExhausted as exc:
            raise CalendarEvaluationRefused(str(exc)) from exc

    def next(self, t: datetime, *, inclusive: bool = False) -> datetime | None:
        """The first tick after `t`, or at `t` when inclusive, or None on exhaustion."""
        # Walk local dates. Sort after UTC conversion since a spring gap can move a
        # wall-clock time past a later tick (DL-260).
        anchor = to_local(t, self.spec.tz).date()
        for offset in range(self._span(anchor)):
            day = anchor + timedelta(days=offset)
            if not self._day_eligible(day):
                continue
            for tick in sorted(self._utc_ticks_on(day)):
                if tick > t or (inclusive and tick == t):
                    return tick
        if self.spec.run_days is not None or self._exclude_gen is not None:
            return None  # an exhausted calendar leaves the job dormant (DL-56, DL-57)
        # Lowering supplies a valid weekday set, so a weekly trigger recurs within 7 days.
        raise JobTimerError(  # pragma: no cover
            "no scheduler occurrence within a year (unreachable: validated block)"
        )

    def count(
        self, lo: datetime, hi: datetime, *, inclusive: bool = False
    ) -> tuple[int, datetime | None, datetime | None]:
        """Return the count, first and last of the distinct ticks through `hi`."""
        first = last = None
        count = 0
        while lo < hi or (inclusive and lo == hi):
            tick = self.next(lo, inclusive=inclusive)
            if tick is None or tick > hi:
                break
            first = first or tick
            last = lo = tick
            count += 1
            inclusive = False
        return count, first, last

    def _span(self, anchor: date) -> int:
        # A weekly day set hits within 7 days. Extended rules can gap for decades (DL-57).
        span = 371
        if self._last_date is not None:
            span = max(span, (self._last_date - anchor).days + 8)
        if self._run_gen is not None and self._run_gen.compiled.bound is None:
            span = max(span, _EXTENDED_SCAN_DAYS)
        if self._exclude_gen is not None:
            bound = self._exclude_gen.compiled.bound
            span = max(span, _EXTENDED_SCAN_DAYS if bound is None else (bound - anchor).days + 8)
        return span

    def _day_eligible(self, day: date) -> bool:
        run, exclude = self.spec.run_days, self.spec.exclude_days
        if isinstance(exclude, frozenset) and day in exclude:
            return False
        if self._exclude_gen is not None and self._exclude_gen.contains(day):
            return False
        if isinstance(run, frozenset):
            return day in run
        if self._run_gen is not None:
            return self._run_gen.contains(day)
        return day.weekday() in self.spec.days

    def _utc_ticks_on(self, day: date) -> list[datetime]:
        spec = self.spec
        if spec.source == "start_times":
            return [
                tick
                for _, tick in start_time_instants(
                    day, spec.times, spec.tz, dst=spec.dst_start_times
                )
            ]
        if spec.source == "start_mins":
            return start_mins_instants(day, spec.times, spec.tz, dst=spec.dst_start_times)
        # Standard row times and generated midnight both use fold=0 (DL-260).
        times = self._row_times.get(day, spec.times)
        return [
            to_utc(datetime(day.year, day.month, day.day, hour, minute), spec.tz)
            for hour, minute in times
        ]
