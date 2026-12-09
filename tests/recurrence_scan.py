"""Bounded, read-only enumeration for recurrence examples."""

from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from dsl41.ir import CatalogIR
from dsl41.job_schedule import capture_specs
from dsl41.job_timer import JobTimer
from dsl41.semantics import DEFAULTS, SemanticSwitches


class Slot(NamedTuple):
    at: datetime
    job: str


class RecurrenceScan:
    """A calendar fixture has an explicit opening and no mutable scheduling state."""

    def __init__(
        self,
        catalog: CatalogIR,
        *,
        start: datetime,
        default_tz: str | None = None,
        tz_aliases: Mapping[str, str] | None = None,
        semantics: SemanticSwitches = DEFAULTS,
    ) -> None:
        self.start = start
        self.timers = {
            job: JobTimer(spec)
            for job, spec in capture_specs(
                catalog, default_tz=default_tz, tz_aliases=tz_aliases, semantics=semantics
            ).items()
        }

    def next_tick(self, job: str, *, after: datetime | None = None) -> datetime | None:
        return self.timers[job].next(
            self.start if after is None else after, inclusive=after is None
        )

    def next_occurrence(self, *, after: datetime | None = None) -> datetime | None:
        return min(
            (at for job in self.timers if (at := self.next_tick(job, after=after)) is not None),
            default=None,
        )

    def through(self, end: datetime, *, after: datetime | None = None) -> list[Slot]:
        if (after is None and end < self.start) or (after is not None and end <= after):
            return []
        slots = []
        for job, timer in self.timers.items():
            at = self.next_tick(job, after=after)
            while at is not None and at <= end:
                slots.append(Slot(at, job))
                at = timer.next(at) if at < end else None
        return sorted(slots)
