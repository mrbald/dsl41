"""A synchronous read that takes long is logged when it returns (DL-572).

The engine reads some paths and services it does not own on its one loop, and a stale mount or
a stalled directory service stalls the loop with the read. `time_watchdog` times such a block
and writes one operator line when it took longer than the threshold. It starts no thread, sets
no deadline and changes nothing about the block: the line is written after the block returns
or raises. A block that never returns writes no line. The module imports nothing of the engine,
so every layer can use it."""

from __future__ import annotations

import contextlib
import json
import sys
import time
from collections.abc import Callable, Iterator

#: The default threshold, in seconds (DL-572).
SLOW_READ_S = 3.0

_clock: Callable[[], float] = time.monotonic

_LINE_BREAKS = {0x85: r"\u0085", 0x2028: r"\u2028", 0x2029: r"\u2029"}


def _one_line(text: str) -> str:
    """`text` escaped so it cannot start a second log line, whatever bytes a path holds."""
    escaped = json.dumps(text, ensure_ascii=False)[1:-1].translate(_LINE_BREAKS)
    return escaped.encode("utf-8", "backslashreplace").decode("utf-8")


def _report(what: str, elapsed: float, threshold_s: float) -> None:
    """One line on stderr, or nothing: a report that cannot be made is dropped, so it never
    replaces the block's own result or exception (DL-572)."""
    stream = sys.stderr
    if stream is None:  # print(file=None) would write to stdout
        return
    try:
        print(
            f"dsl41: WARNING: slow: {_one_line(what)} took {elapsed:.1f} s"
            f" (over {threshold_s:g} s)",
            file=stream,
            flush=True,
        )
    except Exception:  # noqa: BLE001, S110 -- a report that cannot be made is dropped
        pass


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
