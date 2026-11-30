"""A command that changes how it takes a signal says when it has done so.

Not a test file: no test_ prefix, imported by the tests that run a command with a `trap`.
`spawn.json` proves the wrapper launched the shell; it does not prove the shell has run its
`trap` line, and a TERM that arrives first ends the shell by default. The script touches its
mark after the `trap` line, and the test waits for the mark, with the wait it already uses for
a state, before it sends a stop, a kill, a signal or an update.
"""

from __future__ import annotations

import shlex
from pathlib import Path


def armed_mark(directory: Path, name: str) -> Path:
    """The file a command's script touches once its trap is set: a stop sent after it is seen
    reaches the trap, whatever the scheduler did (readiness from the command, never from
    `spawn.json` or a timer)."""
    return directory / f"{name}.armed"


def ignores_term(mark: Path) -> str:
    """A one-line command that ignores TERM, touches `mark` once it does, and runs on."""
    return f"trap '' TERM; touch {shlex.quote(str(mark))}; sleep 30 & wait"
