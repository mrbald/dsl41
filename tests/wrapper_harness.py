"""Start the Tier-0 wrapper as the engine does: by file path, with its spec as the first line
of its stdin, and that pipe kept open as its lifeline (DL-575).

Not a test file: no test_ prefix.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from dsl41 import runner_wrapper
from dsl41.runner_procid import write_all

WRAPPER = Path(runner_wrapper.__file__)


def line(item: Mapping[str, Any] | bytes) -> bytes:
    """One line for the wrapper's stdin: a mapping as JSON, raw bytes as they are."""
    data = item if isinstance(item, bytes) else json.dumps(item).encode()
    return data + b"\n"


def start_wrapper(
    spec: Mapping[str, Any] | bytes,
    *,
    argv: Sequence[str] | None = None,
    **popen: Any,
) -> tuple[subprocess.Popen[bytes], int]:
    """Start the wrapper (or `argv`, a driver of it) with `spec` as its stdin's first line.
    Returns the process and the pipe's write end: the lifeline, which the caller owns and
    closes. The write end is close-on-exec, so no other child holds it."""
    read_end, write_end = os.pipe()
    try:
        proc = subprocess.Popen(
            list(argv) if argv is not None else [sys.executable, str(WRAPPER)],
            stdin=read_end,
            **popen,
        )
    except BaseException:
        os.close(write_end)
        raise
    finally:
        os.close(read_end)
    try:
        write_all(write_end, line(spec))
    except OSError:
        pass  # the wrapper is gone already; its exit says why
    return proc, write_end


def send(lifeline_w: int, item: Mapping[str, Any] | bytes) -> None:
    """Write one input line, or raw bytes when `item` is bytes and needs no newline."""
    write_all(lifeline_w, item if isinstance(item, bytes) else line(item))


def run_wrapper(
    spec: Mapping[str, Any] | bytes,
    *,
    timeout: float = 30,
    argv: Sequence[str] | None = None,
    **popen: Any,
) -> subprocess.CompletedProcess[bytes]:
    """Run the wrapper to its own end with the lifeline open throughout, then close it; the
    output is captured."""
    proc, lifeline_w = start_wrapper(
        spec, argv=argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    finally:
        os.close(lifeline_w)
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
