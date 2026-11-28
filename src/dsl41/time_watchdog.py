"""A synchronous read that takes long, or a loop that ran late, is logged (DL-572, DL-574).

The engine reads some paths and services it does not own on its one loop, and a stale mount or
a stalled directory service stalls the loop with the read. `time_watchdog` times such a block
and writes one operator line when it took longer than the threshold. It starts no thread, sets
no deadline and changes nothing about the block: the line is written after the block returns
or raises. A block that never returns writes no line. The module imports nothing of the engine,
so every layer can use it.

`start_loop_stall_watchdog` is the generic line: a timer of the event loop that writes one line
when it ran later than it meant to, whatever held the loop (DL-574)."""

from __future__ import annotations

import contextlib
import json
import sys
import time
from asyncio import AbstractEventLoop, TimerHandle
from collections.abc import Callable, Iterator

#: The default threshold, in seconds (DL-572); the loop's stall line uses it too (DL-574).
SLOW_READ_S = 3.0

#: How often the loop's timer fires, in seconds (DL-574).
LOOP_PING_S = 1.0

_clock: Callable[[], float] = time.monotonic

_LINE_BREAKS = {0x85: r"\u0085", 0x2028: r"\u2028", 0x2029: r"\u2029"}


def _one_line(text: str) -> str:
    """`text` escaped so it cannot start a second log line, whatever bytes a path holds."""
    escaped = json.dumps(text, ensure_ascii=False)[1:-1].translate(_LINE_BREAKS)
    return escaped.encode("utf-8", "backslashreplace").decode("utf-8")


def _write(line: str) -> None:
    """One line on stderr, or nothing: a report that cannot be made is dropped, so it never
    replaces the block's own result or exception (DL-572)."""
    stream = sys.stderr
    if stream is None:  # print(file=None) would write to stdout
        return
    try:
        print(line, file=stream, flush=True)
    except Exception:  # noqa: BLE001, S110 -- a report that cannot be made is dropped
        pass


def _report(what: str, elapsed: float, threshold_s: float) -> None:
    _write(f"dsl41: WARNING: slow: {_one_line(what)} took {elapsed:.1f} s (over {threshold_s:g} s)")


@contextlib.contextmanager
def time_watchdog(what: str, threshold_s: float = SLOW_READ_S) -> Iterator[None]:
    """Time a synchronous block, as a context manager or as a decorator. When the block took
    longer than `threshold_s`, also when it raised, one line names `what` and the time it took.
    The exception, if any, propagates unchanged (DL-572)."""
    start = _clock()
    try:
        yield
    finally:
        elapsed = _clock() - start
        if elapsed > threshold_s:
            _report(what, elapsed, threshold_s)


class LoopStallWatchdog:
    """A timer of the event loop that re-arms itself and knows when it was due. One that fires
    more than the threshold late writes one line with the lateness, then arms from the present,
    so one stall gives one line. It is no engine input: it reads the monotonic clock only
    (DL-574)."""

    def __init__(self, loop: AbstractEventLoop, period_s: float, threshold_s: float) -> None:
        self._loop = loop
        self._period_s = period_s
        self._threshold_s = threshold_s
        self._due = 0.0
        self._handle: TimerHandle | None = None

    def _arm(self) -> None:
        self._due = _clock() + self._period_s
        self._handle = self._loop.call_later(self._period_s, self._tick)

    def _tick(self) -> None:
        late = _clock() - self._due
        if late > self._threshold_s:
            _write(
                f"dsl41: WARNING: engine loop stalled for at least {late:.1f} s"
                f" (over {self._threshold_s:g} s)"
            )
        self._arm()

    def cancel(self) -> None:
        """Stop re-arming; the armed timer does not fire."""
        if self._handle is not None:
            self._handle.cancel()


def start_loop_stall_watchdog(
    loop: AbstractEventLoop,
    period_s: float = LOOP_PING_S,
    threshold_s: float = SLOW_READ_S,
) -> LoopStallWatchdog:
    """Arm the loop's stall timer on `loop` and return it; `cancel()` ends it (DL-574)."""
    watchdog = LoopStallWatchdog(loop, period_s, threshold_s)
    watchdog._arm()
    return watchdog
