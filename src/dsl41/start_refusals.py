"""Count scheduler refusals served by the trace (runner-design §§9 and 11)."""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from dsl41.display_time import format_local_at
from dsl41.job_schedule import ScheduleSettlement
from dsl41.oracle_state import JobRuntime

type RefusalKey = tuple[str, int, str]


def scheduler_refusal_counts(entries: Iterable[Mapping[str, Any]]) -> dict[RefusalKey, int]:
    """Count by job, run and refused-status class; STARTING and RUNNING share a class.

    Missing provenance or run facts cannot contribute. QUE_WAIT belongs to its own class:
    queue admission has not yet incremented the job's run number.
    """
    counts: dict[RefusalKey, int] = {}
    for entry in entries:
        if entry.get("transition") != "START_REFUSED" or entry.get("start_source") != "scheduler":
            continue
        job, run, status = entry.get("job"), entry.get("run_number"), entry.get("refused_status")
        if not isinstance(job, str) or type(run) is not int or not isinstance(status, str):
            continue
        status_class = "RUNNING" if status in ("STARTING", "RUNNING") else status
        key = (job, run, status_class)
        counts[key] = counts.get(key, 0) + 1
    return counts


def missed_start_lines(
    since: datetime,
    until: datetime,
    settlements: tuple[ScheduleSettlement, ...],
    rows: Mapping[str, JobRuntime],
) -> list[str]:
    """Present committed downtime counts without reporting iced or already armed held jobs."""
    missed = [
        item
        for item in settlements
        if item.reason == "downtime"
        and not rows[item.job].on_ice
        and not (rows[item.job].on_hold and rows[item.job].armed)
    ]
    if not missed:
        return []
    counts: dict[str, tuple[int, datetime]] = {}
    for item in missed:
        count, last = counts.get(item.job, (0, item.last))
        counts[item.job] = (count + item.count, max(last, item.last))
    total = sum(count for count, _ in counts.values())
    starts = "1 scheduled start was" if total == 1 else f"{total} scheduled starts were"
    first = min(since, *(item.first for item in missed))
    return [
        f"engine was down {format_local_at(first)} to {format_local_at(until)}; {starts} missed and will not run late",
        *(
            f"  {job}: {count} missed, last {format_local_at(last)}"
            for job, (count, last) in sorted(counts.items())
        ),
    ]
