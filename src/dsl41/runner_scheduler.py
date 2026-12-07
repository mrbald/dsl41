"""Runner scheduler (runner-design §5): turn due job ticks into STARTJOB events.

The scheduler fires UNCONDITIONALLY: SEM-32 arm-and-wait (Q3, DL-58) and SEM-33
run_window stay oracle-side. While the engine is up a late tick still fires,
stamped at the tick; across downtime missed ticks are dropped AND journaled
at resume, never fired late (PENDING: E9).
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime

from dsl41.ir import CatalogIR
from dsl41.job_timer import JobTimer, JobTimerError, TimerSpec, resolve_zone
from dsl41.oracle_state import Event
from dsl41.reload_diff import catalog_hash_v2
from dsl41.runner_clock import EngineError
from dsl41.semantics import DEFAULTS as DEFAULT_SWITCHES
from dsl41.semantics import SemanticSwitches


@contextmanager
def _schedule_errors() -> Iterator[None]:
    try:
        yield
    except JobTimerError as exc:
        raise EngineError(str(exc)) from exc.__cause__


class Scheduler:
    """Own each job's next tick and replacement backlog (runner-design §5)."""

    def __init__(
        self,
        catalog: CatalogIR,
        *,
        start: datetime,
        default_tz: str | None = None,
        tz_aliases: Mapping[str, str] | None = None,
        semantics: SemanticSwitches | None = None,
    ) -> None:
        with _schedule_errors():
            base_tz = resolve_zone(default_tz, "--timezone", tz_aliases) if default_tz else None
        # the wiring inputs stay read-only properties, so the runtime profile the period pins
        # comes from the inputs the plans use; a mutable attribute would let an edit pin
        # one timezone while `_plans` run under another (period-model ss2.1, DL-130)
        self._default_tz = default_tz
        self._tz_aliases: dict[str, str] = dict(tz_aliases or {})
        #: the switches the extended calendars compile under; an engine refuses a scheduler
        #: whose switches are not its own (DL-252)
        self._semantics = semantics or DEFAULT_SWITCHES
        # the catalog the plans compiled from is pinned as its v2 hash; an object reference
        # could mutate and the gate would then bless stale plans under the new identity
        self._catalog_hash = catalog_hash_v2(catalog)
        # SEM-35 treats an absent alias map as permission to resolve a city name.
        self._zone_map = None if tz_aliases is None else dict(tz_aliases)
        self._plans: dict[str, JobTimer] = {}
        with _schedule_errors():
            for name in catalog.jobs:
                spec = TimerSpec.capture(
                    catalog,
                    name,
                    semantics=self._semantics,
                    aliases=self._zone_map,
                    base_tz=base_tz,
                )
                if spec is not None:
                    self._plans[name] = JobTimer(spec)
        self._next: dict[str, datetime] = {}
        #: each job's last tick `pop_due` consumed; `replace` reads it
        self._consumed: dict[str, datetime] = {}
        #: per rebuilt job, the old plan's ticks still owed at the update, in order, and where
        #: its new plan starts: (instant, inclusive). `pop_due` fires the owed ticks first.
        self._owed: dict[str, tuple[list[datetime], tuple[datetime, bool]]] = {}
        self.reset(start)

    @property
    def default_tz(self) -> str | None:
        return self._default_tz

    @property
    def tz_aliases(self) -> dict[str, str]:
        return dict(self._tz_aliases)  # a copy: mutating it moves nothing here

    @property
    def catalog_hash(self) -> str:
        return self._catalog_hash

    @property
    def semantics(self) -> SemanticSwitches:
        return self._semantics

    def reset(self, start: datetime) -> None:
        """Re-anchor every job's next tick at or after `start`; a tick exactly at `start` counts.

        A crash between same-instant siblings leaves one unjournaled, and an exclusive
        re-anchor would drop it unrecorded (period-model ss6: the cutoff barrier). The
        RESUME sweep skips a tick the engine already admitted; the scheduler does not
        encode that (DL-166). A job whose calendar is exhausted gets no entry (DL-56)."""
        self._next = {}
        self._owed = {}
        for job, plan in self._plans.items():
            occ = self._occurrence(plan, start, inclusive=True)
            if occ is not None:
                self._next[job] = occ

    def replace(
        self,
        catalog: CatalogIR,
        *,
        added: Collection[str],
        changed: Collection[str],
        removed: Collection[str],
        now: datetime,
        default_tz: str | None,
        tz_aliases: Mapping[str, str] | None,
        semantics: SemanticSwitches | None,
    ) -> None:
        """An update's selective replacement (spec-reload): the plans follow `catalog` and the
        estate settings `default_tz`, `tz_aliases` and `semantics`, taken as the constructor
        takes them. A settings change marks every job changed, so every plan is rebuilt.

        A removed job's plan and next tick go; a job whose type changed is removed and added.
        A new definition takes effect at `now`, the application instant. A changed job's old
        plan still owes its ticks after the job's last consumed tick and at or before `now`:
        `pop_due` fires them late with their own stamps, or resume's sweep drops and journals
        them (E9). Its new plan, and an added job's, counts from `now`: inclusive, unless the
        job's last consumed tick is at or after `now`, which is then the exclusive anchor, so
        no tick fires twice. An unchanged job keeps its plan and its next tick. New settings
        with a job left out of `added` and `changed` are refused, so no plan runs under
        settings it was not compiled for (DL-130). Every plan is compiled before any is
        replaced, so a refusal changes nothing. The catalog hash follows.
        """
        if (set(removed) & catalog.jobs.keys()) - set(added):
            raise EngineError("replace: a removed job is still in the catalog")
        missing = sorted((set(added) | set(changed)) - catalog.jobs.keys())
        if missing:
            raise EngineError(f"replace: not in the catalog: {', '.join(missing)}")
        switches = semantics or DEFAULT_SWITCHES
        zone_map = None if tz_aliases is None else dict(tz_aliases)
        moved = (default_tz, zone_map, switches) != (
            self._default_tz,
            self._zone_map,
            self._semantics,
        )
        kept = sorted(catalog.jobs.keys() - set(added) - set(changed))
        if moved and kept:
            raise EngineError(
                f"replace: the settings changed and these jobs were not rebuilt: {', '.join(kept)}"
            )
        with _schedule_errors():
            base_tz = resolve_zone(default_tz, "--timezone", tz_aliases) if default_tz else None
            plans = {}
            for name in sorted({*added, *changed}):
                spec = TimerSpec.capture(
                    catalog, name, semantics=switches, aliases=zone_map, base_tz=base_tz
                )
                plans[name] = None if spec is None else JobTimer(spec)
        owed = {name: self._owed_until(name, now) for name in changed}
        self._catalog_hash = catalog_hash_v2(catalog)
        self._default_tz = default_tz
        self._tz_aliases = dict(tz_aliases or {})
        self._semantics = switches
        self._zone_map = zone_map
        for name in {*removed, *plans}:
            self._plans.pop(name, None)
            self._next.pop(name, None)
            self._owed.pop(name, None)
        for name, plan in plans.items():
            seen = self._consumed.get(name)
            start = (seen, False) if seen is not None and seen >= now else (now, True)
            if plan is not None:
                self._plans[name] = plan
            backlog = owed.get(name, [])
            if backlog:
                self._owed[name] = (backlog, start)
                self._next[name] = backlog[0]
                continue
            occ = None if plan is None else self._occurrence(plan, start[0], inclusive=start[1])
            if occ is not None:
                self._next[name] = occ

    def _owed_until(self, job: str, now: datetime) -> list[datetime]:
        """The job's pending ticks at or before `now`, in order."""
        ticks: list[datetime] = []
        tick = self._next.get(job)
        while tick is not None and tick <= now:
            ticks.append(tick)
            tick = self._following(job, tick)
        return ticks

    def _following(self, job: str, tick: datetime) -> datetime | None:
        """The job's tick after `tick`: an owed one of its old plan, else its plan's own,
        from where the new plan starts."""
        plan = self._plans.get(job)
        if job not in self._owed:
            assert plan is not None  # a job with a next tick and nothing owed has a plan
            return self._occurrence(plan, tick, inclusive=False)
        backlog, (start, inclusive) = self._owed[job]
        later = [owed for owed in backlog if owed > tick]
        if later:
            return later[0]
        if plan is None:
            return None
        if tick < start:
            return self._occurrence(plan, start, inclusive=inclusive)
        return self._occurrence(plan, tick, inclusive=False)

    def next_occurrence(self) -> datetime | None:
        """Earliest pending tick across all jobs (naive UTC), or None."""
        return min(self._next.values(), default=None)

    def upcoming(self) -> list[tuple[datetime, str]]:
        """Each scheduled job's NEXT tick, due-ordered, one entry per job (ss10 `timers` verb,
        DL-65)."""
        return sorted((tick, job) for job, tick in self._next.items())

    def next_tick(self, job: str) -> datetime | None:
        """`job`'s next tick, as `upcoming` lists it; None for a job with nothing that ticks
        or an exhausted calendar (`explain`'s wake, DL-534)."""
        return self._next.get(job)

    def pop_due(self, upto: datetime) -> list[Event]:
        """Consume every tick due at or before `upto`; return its STARTJOB event, stamped at
        the tick and ordered by (tick, job).

        A stalled engine fires its backlog late but truthfully stamped. Resume's sweep
        derives ticks missed across DOWNTIME with this call, then drops and journals them
        (PENDING: E9)."""
        due: list[tuple[datetime, str]] = []
        exhausted: list[str] = []
        for job, tick in self._next.items():
            nxt: datetime | None = tick
            last: datetime | None = None
            while nxt is not None and nxt <= upto:
                due.append((nxt, job))
                last = nxt
                nxt = self._following(job, nxt)
            if last is not None:
                self._consumed[job] = last
                owed = self._owed.get(job)
                if owed is not None and owed[0][-1] <= last:
                    del self._owed[job]  # every owed tick is consumed; the new plan runs on
            if nxt is None:
                exhausted.append(job)  # calendar ran out mid-run: dormant (DL-56)
            else:
                self._next[job] = nxt
        for job in exhausted:
            del self._next[job]
        due.sort()
        return [Event(at=tick, kind="STARTJOB", payload={"job": job}) for tick, job in due]

    @staticmethod
    def _occurrence(plan: JobTimer, t: datetime, *, inclusive: bool) -> datetime | None:
        with _schedule_errors():
            return plan.next(t, inclusive=inclusive)
