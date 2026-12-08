"""Bisimulation harness (runner-design ss13, DL-41 decision 9).

Drives Engine(VirtualClock, inert FakeAdapter) through the Oracle's
feed()/run_script()/trace()/store surface so every SEM trace test in
test_oracle.py parametrizes over the Oracle-direct and Engine paths
unchanged (the autouse fixture there flips which one the oracle() helper
builds).

The FakeAdapter runs default=None (inert): SEM scripts inject STATUS
completions themselves -- the script IS the adapter, exactly as in
oracle-direct runs -- so identical traces are a pinned property, not a
tautology: the engine's advance()-driven timer path, dispatch table, and
event queueing all sit between the script and the oracle in this mode.

All harnesses share one never-closed module-level event loop: adapter tasks
must span feed() calls, per-harness loops would leak fds under
hypothesis-driven tests (hundreds of live harnesses inside one example run),
and Engine.shutdown() at fixture teardown cancels each harness's parked
tasks so nothing is garbage-collected while pending.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from dsl41.ir import CatalogIR
from dsl41.oracle_state import Event, RuntimeState, TraceEntry
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import VirtualClock
from dsl41.semantics import SemanticSwitches

_LOOP: asyncio.AbstractEventLoop | None = None


def _loop() -> asyncio.AbstractEventLoop:
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
    return _LOOP


class EngineHarness:
    """Oracle-compatible facade over an Engine driven step-by-step:
    feed(ev) = inject + run_until_quiescent(horizon=ev.at), so the virtual
    clock never runs ahead of the script -- matching the oracle's own lazy
    timer discipline (timers fire when the script's clock reaches them)."""

    def __init__(
        self,
        catalog: CatalogIR,
        *,
        semantics: SemanticSwitches | None = None,
        schedule_opening: datetime | None = None,
    ) -> None:
        adapter = FakeAdapter(default=None)
        self.engine = Engine(
            catalog,
            clock=VirtualClock() if schedule_opening is None else VirtualClock(schedule_opening),
            adapters={"CMD": adapter, "FW": adapter},
            semantics=semantics,
            enable_schedules=schedule_opening is not None,
        )

    @property
    def store(self) -> RuntimeState:
        return self.engine.oracle.store

    def feed(self, ev: Event) -> list[Event]:
        # source=None: oracle-direct scripts carry no provenance, and cause
        # strings are a function of the input INCLUDING source (DL-68) -- a
        # "control" tag here would break trace identity by construction
        self.engine.inject(ev, source=None)
        return self.advance(ev.at)

    def advance(self, at: datetime) -> list[Event]:
        quarantined = len(self.engine.quarantined)
        emitted = _loop().run_until_complete(self.engine.run_until_quiescent(at))
        if len(self.engine.quarantined) > quarantined:
            # an unattributed input is engine-made, so the engine quarantines
            # what the oracle raises on (concurrency-model ss4): the facade
            # raises the same fault, as the oracle fed directly does
            raise self.engine.quarantined[-1][1]
        return emitted

    def run_script(self, events: list[Event]) -> list[TraceEntry]:
        for ev in events:
            self.feed(ev)
        return self.trace()

    def trace(self) -> list[TraceEntry]:
        return self.engine.oracle.trace()

    def close(self) -> None:
        _loop().run_until_complete(self.engine.shutdown())
