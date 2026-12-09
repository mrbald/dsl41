"""The fork leak test over the SEM corpus (concurrency-model ss4).

The engine dry-applies every input on `Oracle.fork()` before it logs
the input. Two things must hold for that to be sound, and this harness
checks both on every feed of every SEM trace test in test_oracle.py (the
`fork` param of its autouse fixture):

- the dry apply leaves the original's canonical state and trace
  byte-equal to what they were, and
- the fork's result equals the real apply's: the same state, the same
  trace and emitted events as the original appended, or the same
  exception. A fork's trace and emitted log start empty, so they are
  compared with the original's tail.

`state_bytes` serializes every attribute the fork must copy, the host
instances' configurations on the store's executor included. `COPIED`,
`FRESH`, `IDLE`, `REBUILT` and `SHARED` name every attribute an `Oracle` and a
`RuntimeState` hold,
and test_dry_apply.py pins the two sets against `vars()`, so a new
attribute cannot escape the check by being added after it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from dsl41.canon import canonical_bytes
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.scan_chart import SCAN_KEY

#: Oracle attributes the fork copies, so a dry apply cannot reach them.
ORACLE_COPIED = frozenset(
    {
        "store",
        "_queue",
        "_now",
        "_opening_release",
        "_scan_owed",
        "_wake_owed",
        "_woken",
        "_edited_jobs",
        "_seeded",
        "_tz_cache",
        "_calendars",
        "_window_starts",
    }
)
#: Oracle attributes the fork starts empty: the append-only history, which
#: an apply reads only by slicing from a length it saved itself.
ORACLE_FRESH = frozenset({"_trace", "_emitted", "_kill_emissions"})
ORACLE_REBUILT = frozenset({"schedule_calculations"})
#: Oracle attributes false or empty between inputs, so a fork starts with the
#: same: the settlements owed inside a cascade (DL-340), whether the scan's
#: last `readmit` moved its waiter, the instances a macrostep reached
#: (DL-350), and the items and the root of the dispatch in flight (DL-351).
ORACLE_IDLE = frozenset(
    {
        "_late_settlements",
        "_readmitted",
        "_reached",
        "_items",
        "_rooted",
        "status_observations",
        "stop_protection",
    }
)
#: Oracle attributes the fork shares: set by the constructor and replaced
#: whole only by an update's `replace_catalog`, never edited; `_cap`, the item
#: cap, follows the catalog's job count (DL-351), and `_members_of`, the
#: box-to-members index, the catalog.
ORACLE_SHARED = frozenset(
    {
        "catalog",
        "semantics",
        "_referencers",
        "_members_of",
        "_pool",
        "_tz_aliases",
        "_default_tz",
        "_cap",
    }
)
#: RuntimeState attributes. The fork copies every one (scalars by value).
STORE_COPIED = frozenset(
    {
        "_jobs",
        "_globals",
        "_timers",
        "_timer_seq",
        "_period_id",
        "_consumed",
        "_enqueue_counter",
        "_snapshots",
        "_tombstones",
        "_global_tombstones",
        "schedule_seq",
        "schedule_floor",
        "schedule_specs",
        "schedule_settlements",
    }
)
#: RuntimeState attributes the fork gives its own value rather than a
#: shallow copy: the store's executor, copied by `Executor.fork`
#: (statechart-engine ss11, DL-339).
#: The phase is its assembly instance's configuration.
STORE_REBUILT = frozenset({"machines"})
#: RuntimeState attributes the store's fork shares: the source of the job
#: instances (DL-341), which the oracle's fork then rebinds to its twin
#: (`Oracle.fork`).
STORE_SHARED = frozenset({"job_instance"})


def _when(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat()


def _event(ev: Event) -> object:
    return ev.model_dump(mode="json")


def history(oracle: Oracle) -> tuple[int, int]:
    """The lengths of the trace and the emitted log: where a fork taken now
    starts them."""
    return len(oracle._trace), len(oracle._emitted)


def state_bytes(oracle: Oracle, since: tuple[int, int] = (0, 0)) -> bytes:
    """The canonical bytes of everything a dry apply could change, with the
    trace and the emitted log from `since` (a `history` reading) on."""
    store = oracle.store
    traced, emitted = since
    doc = {
        "jobs": {name: row.model_dump(mode="json") for name, row in store.job.items()},
        "globals": {name: row.model_dump(mode="json") for name, row in store.globals_.items()},
        # the queue scan's coordinator's configuration: a dispatch on a fork must not reach
        # the original's (DL-372); `Oracle._check_scan_idle` checks that it is idle
        "queue_scan": sorted(store.machines.active(SCAN_KEY)),
        # the heap's array layout, not only its firing order: a fork that
        # shared the list would reorder it here first
        "timers": [[_when(due), token, _event(ev)] for due, token, ev in store._timers],
        "timer_seq": store.timer_seq,
        "schedule_seq": store.schedule_seq,
        "schedule_floor": _when(store.schedule_floor),
        "schedule_specs": {name: repr(spec) for name, spec in store.schedule_specs.items()},
        "schedule_settlements": [
            item.model_dump(mode="json") for item in store.schedule_settlements
        ],
        "schedule_faults": [
            item.model_dump(mode="json") for item in oracle.schedule_calculations.faults
        ],
        "stop_protection": [fact.model_dump(mode="json") for fact in oracle.stop_protection],
        "period": [store._period_id, store._phase],
        "consumed": dict(store.consumed),
        "enqueue_counter": store.enqueue_counter,
        "snapshots": sorted(store._snapshots),
        "tombstones": {name: row.model_dump(mode="json") for name, row in store.tombstones.items()},
        "global_tombstones": dict(store.global_tombstones),
        "trace": [entry.model_dump(mode="json") for entry in oracle._trace[traced:]],
        "emitted": [_event(ev) for ev in oracle._emitted[emitted:]],
        "kill_emissions": [index - emitted for index in oracle._kill_emissions if index >= emitted],
        "queue": [_event(ev) for ev in oracle._queue],
        "now": _when(oracle._now),
        "status_observations": None
        if oracle.status_observations is None
        else [
            [row.event, _when(row.at), row.job, row.run_number, row.transition, row.exit_code]
            for row in oracle.status_observations
        ],
        "opening_release": list(oracle._opening_release),
        "flags": [oracle._scan_owed, oracle._wake_owed],
        "woken": dict(oracle._woken),
        "edited_jobs": dict(oracle._edited_jobs),
        "seeded": {name: list(seed) for name, seed in oracle._seeded.items()},
        "tz_cache": sorted(oracle._tz_cache),
        "calendars": sorted(oracle._calendars),
        "window_starts": (
            None if oracle._window_starts is None else [list(w) for w in oracle._window_starts]
        ),
        "late_settlements": sorted(
            [job, late.old, late.new, late.run, late.done, late.released]
            for job, lates in oracle._late_settlements.items()
            for late in lates
        ),
    }
    return canonical_bytes(doc)


class ForkCheckedOracle(Oracle):
    """An Oracle whose every input is first applied on a fork."""

    def feed(self, ev: Event) -> list[Event]:
        return self._checked(lambda oracle: Oracle.feed(oracle, ev))

    def advance(self, now: datetime) -> list[Event]:
        return self._checked(lambda oracle: Oracle.advance(oracle, now))

    def _checked(self, step: Callable[[Oracle], list[Event]]) -> list[Event]:
        before = state_bytes(self)
        since = history(self)
        fork = self.fork()
        dry: list[Event] = []
        dry_fault: Exception | None = None
        try:
            dry = step(fork)
        except Exception as exc:  # noqa: BLE001 -- compared with the real apply's below
            dry_fault = exc
        assert state_bytes(self) == before, "a dry apply on a fork changed the original"
        try:
            real = step(self)
        except Exception as exc:
            assert dry_fault is not None, f"only the real apply raised: {exc!r}"
            assert (type(exc), str(exc)) == (type(dry_fault), str(dry_fault))
            assert state_bytes(fork) == state_bytes(self, since), "the fork's result differs"
            raise
        assert dry_fault is None, f"only the dry apply raised: {dry_fault!r}"
        assert state_bytes(fork) == state_bytes(self, since), "the fork's result differs"
        assert [_event(ev) for ev in dry] == [_event(ev) for ev in real]
        return real
