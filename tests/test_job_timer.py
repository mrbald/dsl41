"""The detached recurrence value and caller boundaries (DL-590)."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from dsl41.autocal import CalendarRuleError
from dsl41.ir import CatalogIR, lower_source
from dsl41.job_timer import JobTimer, JobTimerError, TimerSpec, resolve_zone
from dsl41.rehearse_check import scheduled_ticks
from dsl41.runner_clock import EngineError
from dsl41.runner_preflight import preflight
from recurrence_scan import RecurrenceScan
from test_reload_update import active_schedule, consume_owned_tick, pending_slots, swap_schedule
from dsl41.semantics import DEFAULTS

TICK = datetime(2026, 1, 1, 8)
WEST = "America/New_York"


def _catalog(schedule: str, calendars: str = "") -> CatalogIR:
    return lower_source(
        f"{calendars}\ninsert_job: j\njob_type: c\ncommand: x\nmachine: localhost\n"
        f"date_conditions: 1\n{schedule}\n"
    )


def _spec(catalog: CatalogIR, **settings) -> TimerSpec:
    spec = TimerSpec.capture(catalog, "j", **settings)
    assert spec is not None
    return spec


@pytest.mark.parametrize(
    "offset,initial,popped,cadence",
    [
        (timedelta(microseconds=-1), TICK, [], {"j": 1}),
        (timedelta(0), TICK, [TICK], {"j": 1}),
        (timedelta(microseconds=1), TICK + timedelta(days=1), [TICK], {}),
        (timedelta(seconds=15), TICK + timedelta(days=1), [TICK], {}),
    ],
)
def test_scheduler_and_cadence_keep_subminute_boundaries(offset, initial, popped, cadence):
    catalog = _catalog('start_times: "08:00"')
    anchor = TICK + offset
    assert JobTimer(_spec(catalog)).next(anchor, inclusive=True) == initial
    scan = RecurrenceScan(catalog, start=TICK - timedelta(minutes=1))
    assert [slot.at for slot in scan.through(anchor)] == popped
    assert scan.next_tick("j", after=anchor) == (TICK + timedelta(days=1) if popped else TICK)
    assert scheduled_ticks(catalog, start=anchor, horizon=TICK + timedelta(seconds=15)) == cadence
    assert scheduled_ticks(catalog, start=TICK, horizon=anchor) == ({"j": 1} if popped else {})


@pytest.mark.parametrize("consumed", [False, True])
@pytest.mark.parametrize("offset_us", [-1, 0, 1, 15_000_000])
def test_native_swap_partitions_old_slots_at_subminute_bounds(consumed, offset_us):
    previous = TICK - timedelta(days=1)
    oracle = active_schedule(_catalog('start_times: "08:00"'), previous - timedelta(minutes=1))
    if consumed:
        assert consume_owned_tick(oracle, "j") == previous
        assert consume_owned_tick(oracle, "j", index=3) == TICK
    chosen = TICK + timedelta(microseconds=offset_us)
    # An admitted swap may not regress behind the latest consumed slot.
    at = max(chosen, TICK) if consumed else chosen
    swap_schedule(oracle, _catalog('start_times: "08:00,08:01"'), at)
    old = tuple(oracle.store.schedule_settlements)
    if consumed:
        assert old == ()
    else:
        [settled] = old
        assert (settled.reason, settled.count, settled.first, settled.last) == (
            "swap",
            1 if offset_us < 0 else 2,
            previous,
            previous if offset_us < 0 else TICK,
        )
    expected = TICK if not consumed and offset_us < 0 else TICK + timedelta(minutes=1)
    assert pending_slots(oracle) == [(expected, "j")]


@pytest.mark.parametrize(
    "offset_us,expected", [(-1, TICK), (0, TICK + timedelta(days=1)), (1, TICK + timedelta(days=1))]
)
def test_native_swap_new_recurrence_is_strictly_after_the_swap(offset_us, expected):
    oracle = active_schedule(_catalog('start_times: "09:00"'), TICK - timedelta(minutes=1))
    swap_schedule(
        oracle, _catalog('start_times: "08:00"'), TICK + timedelta(microseconds=offset_us)
    )
    assert oracle.store.schedule_settlements == []
    assert pending_slots(oracle) == [(expected, "j")]


def test_interval_counts_distinct_ticks_and_uses_open_closed_bounds():
    catalog = _catalog(f'timezone: {WEST}\nstart_times: "02:30,03:30,04:00"')
    timer = JobTimer(_spec(catalog, semantics=replace(DEFAULTS, dst_start_times="fold0")))
    first = datetime(2026, 3, 8, 7, 30)  # 02:30 and 03:30 coalesce at the same instant
    last = datetime(2026, 3, 8, 8)
    assert timer.next(first, inclusive=True) == first
    assert timer.next(first) == last
    assert timer.count(first - timedelta(microseconds=1), last) == (2, first, last)
    assert timer.count(first, last) == (1, last, last)
    assert timer.count(first, first) == (0, None, None)
    assert timer.count(last, first) == (0, None, None)
    assert timer.count(first, last - timedelta(microseconds=1)) == (0, None, None)
    assert timer.next(first, inclusive=True) == first


@pytest.mark.parametrize(
    "trigger,mode,anchor,expected",
    [
        ('start_times: "02:05,02:25,03:05"', "vendor", (3, 8, 7, 0), (3, 8, 7, 0, 5)),
        ('start_times: "02:05,02:25,03:05"', "fold0", (3, 8, 7, 0), (3, 8, 7, 5)),
        ("start_mins: 0,30", "vendor", (3, 8, 6, 31), (3, 8, 7, 0)),
        ("start_mins: 0,30", "fold0", (3, 8, 6, 31), (3, 8, 7, 0)),
        ('start_times: "01:30"', "vendor", (11, 1, 5, 0), (11, 1, 6, 30)),
        ('start_times: "01:30"', "fold0", (11, 1, 5, 0), (11, 1, 5, 30)),
        ("start_mins: 30", "vendor", (11, 1, 5, 30), (11, 1, 6, 30)),
        ("start_mins: 30", "fold0", (11, 1, 5, 30), (11, 1, 7, 30)),
    ],
)
def test_next_matches_fixed_dst_instants(trigger, mode, anchor, expected):
    catalog = _catalog(f"timezone: {WEST}\n{trigger}")
    timer = JobTimer(_spec(catalog, semantics=replace(DEFAULTS, dst_start_times=mode)))
    assert timer.next(datetime(2026, *anchor)) == datetime(2026, *expected)


@pytest.mark.parametrize("mode,day", [("first-full", 5), ("partial", 1)])
def test_wekr_at_year_boundary(mode, day):
    catalog = _catalog("run_calendar: weeks", "extended_calendar: weeks\ncondition: WEKRMON#1\n")
    settings = replace(DEFAULTS, wekr_first_week=mode)
    timer = JobTimer(_spec(catalog, semantics=settings))
    assert timer.next(datetime(2025, 12, 31, 23, 59)) == datetime(2026, 1, day)
    assert _spec(catalog, semantics=settings) != _spec(
        catalog,
        semantics=replace(
            DEFAULTS, wekr_first_week="partial" if mode == "first-full" else "first-full"
        ),
    )


def test_snapshot_retains_calendar_dependency_values_after_source_mutation():
    calendars = """calendar: stop
07/02/2026

calendar: hols
07/02/2026

cycle: period
start_date: 07/01/2026
end_date: 07/03/2026

extended_calendar: run
holcal: hols
holiday: N
cyccal: period
condition: CWRK#2

"""
    catalog = _catalog(
        'run_calendar: run\nexclude_calendar: stop\ntimezone: site\nstart_times: "08:00"', calendars
    )
    aliases = {"site": WEST}
    spec = _spec(catalog, aliases=aliases)
    expected = datetime(2026, 7, 3, 12)
    anchor = datetime(2026, 7, 1)
    timer = JobTimer(spec)
    assert timer.next(anchor) == expected
    assert timer.count(anchor, expected + timedelta(days=1)) == (1, expected, expected)
    assert timer.next(expected) is None

    for mutate in (
        lambda c: c.calendars["hols"].dates.clear(),
        lambda c: c.cycles["period"].periods.append(("08/01/2026", "08/03/2026")),
        lambda c: c.calendars["run"].conditions.append("CWRK#1"),
        lambda c: c.calendars["stop"].dates.append("07/03/2026"),
    ):
        changed = catalog.model_copy(deep=True)
        mutate(changed)
        assert _spec(changed, aliases=aliases) != spec

    source = catalog.jobs["j"].schedule
    assert source is not None and source.start_times
    source.start_times[0].hour = 9
    catalog.calendars["hols"].dates.clear()
    catalog.calendars["run"].conditions.clear()
    catalog.calendars["stop"].dates.append("07/03/2026")
    catalog.cycles["period"].periods.clear()
    aliases["site"] = "UTC"
    assert JobTimer(spec).next(anchor) == expected
    assert timer.next(anchor) == expected
    with pytest.raises(FrozenInstanceError):
        setattr(spec, "days", frozenset())
    with pytest.raises(AttributeError):
        setattr(timer, "spec", spec)


def test_snapshot_equality_normalizes_inputs_and_ignores_metadata():
    original = _catalog('days_of_week: mo,tu\ntimezone: site\nstart_times: "09:00,08:00"')
    same = _catalog(
        'days_of_week: tu,mo\ntimezone: america/new_york\nstart_times: "08:00,09:00"\nrun_window: "00:00-23:59"'
    )
    spec = _spec(original, aliases={"site": WEST, "unused": "UTC"})
    assert spec == _spec(same)
    assert hash(spec) == hash(_spec(same))
    assert spec != _spec(original, aliases={"site": "UTC"})
    assert spec != _spec(
        original, aliases={"site": WEST}, semantics=replace(DEFAULTS, dst_start_times="fold0")
    )
    assert spec == _spec(
        original, aliases={"site": WEST}, semantics=replace(DEFAULTS, queued_recheck="1")
    )
    assert _spec(_catalog("start_mins: 10,0")) == _spec(
        _catalog("days_of_week: all\nstart_mins: 0,10")
    )
    assert _spec(_catalog("start_mins: 10")) != _spec(_catalog("start_mins: 0"))
    assert _spec(_catalog("start_mins: 10")) != _spec(
        _catalog("start_mins: 10"), base_tz=resolve_zone(WEST, "--timezone", None)
    )


def test_replacing_the_zone_updates_the_spec_equality_inputs():
    catalog = _catalog('start_times: "08:00"')
    utc = _spec(catalog, base_tz=ZoneInfo("UTC"))
    local = replace(utc, tz=ZoneInfo(WEST))
    assert local != utc
    assert local == _spec(catalog, base_tz=ZoneInfo(WEST))
    anchor = TICK - timedelta(hours=1)
    assert JobTimer(utc).next(anchor) == TICK
    assert JobTimer(local).next(anchor) == TICK + timedelta(hours=5)


def test_standard_days_ignore_row_times_when_triggered_by_job_and_keep_them_otherwise():
    rows = "calendar: dates\n12/31/2026 18:45:59\n01/01/2027\n\n"
    equivalent = "calendar: dates\n01/01/2027 00:00\n12/31/2026 18:45\n\n"
    changed = equivalent.replace("18:45", "18:46")
    spec = _spec(_catalog("run_calendar: dates", rows))
    assert spec == _spec(_catalog("run_calendar: dates", equivalent))
    assert spec != _spec(_catalog("run_calendar: dates", changed))
    assert JobTimer(spec).next(datetime(2026, 12, 31)) == datetime(2026, 12, 31, 18, 45)
    assert JobTimer(spec).next(datetime(2026, 12, 31, 18, 45)) == datetime(2027, 1, 1)
    assert JobTimer(spec).next(datetime(2027, 1, 1)) is None
    assert _spec(_catalog("run_calendar: dates\nstart_mins: 0", rows)) == _spec(
        _catalog("run_calendar: dates\nstart_mins: 0", changed)
    )


def test_year_9999_can_return_a_tick_before_exhaustion_raises():
    catalog = _catalog(
        'run_calendar: dates\nstart_times: "08:00"', "calendar: dates\n12/31/9999\n\n"
    )
    tick = datetime(9999, 12, 31, 8)
    timer = JobTimer(_spec(catalog))
    assert timer.next(tick - timedelta(microseconds=1)) == tick
    assert timer.next(tick, inclusive=True) == tick
    assert timer.count(tick - timedelta(microseconds=1), tick) == (1, tick, tick)
    with pytest.raises(OverflowError):
        timer.next(tick)
    assert scheduled_ticks(catalog, start=tick, horizon=tick) == {"j": 1}


def test_window_only_has_no_timer():
    assert TimerSpec.capture(_catalog('run_window: "08:00-09:00"'), "j") is None


def test_preflight_still_uses_the_local_day_and_keeps_calendar_errors():
    catalog = _catalog(f"run_calendar: dates\ntimezone: {WEST}", "calendar: dates\n01/01/2026\n\n")
    midnight = datetime(2026, 1, 2, 5)
    before = preflight(catalog, execution=False, start=midnight - timedelta(microseconds=1))
    assert not [item for item in before if item.code == "calendar"]
    for anchor in (midnight, midnight + timedelta(microseconds=1)):
        [item] = [
            i for i in preflight(catalog, execution=False, start=anchor) if i.code == "calendar"
        ]
        assert (item.severity, item.message) == (
            "WARN",
            "run_calendar 'dates' is exhausted: last eligible date 2026-01-01 lies"
            " before the run start -- the job never fires (DL-56)",
        )
    bad = _catalog(
        "run_calendar: run\ntimezone: invalid/zone", "extended_calendar: run\nholcal: missing\n\n"
    )
    with pytest.raises(JobTimerError, match="holcal 'missing'") as timer_error:
        _spec(bad)
    assert type(timer_error.value.__cause__) is CalendarRuleError
    with pytest.raises(EngineError, match="holcal 'missing'") as scheduler_error:
        scheduled_ticks(bad, start=TICK, horizon=TICK)
    assert type(scheduler_error.value.__cause__) is CalendarRuleError
    assert scheduler_error.value.code is None
    assert [item.code for item in preflight(bad, execution=False, start=TICK)] == [
        "calendar",
        "timezone",
    ]
