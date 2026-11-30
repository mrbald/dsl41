"""Per-run wrapper shim: the Tier-0 process-lifecycle recorder.

Spec: docs/runner-design.md ss6a (DL-41a), docs/wrapper-protocol.md (the spool format
this module writes is the tier's frozen public contract, DL-42). STDLIB ONLY: it imports
nothing from dsl41 and nothing third-party. Its dumbness is a correctness property and
the extraction boundary (DL-42; import-graph test in tests/test_runner_lifecycle.py).
Its one non-stdlib import is the sibling stdlib-only ``runner_procid``, which holds the
durability and identity helpers the engine shares (DL-72). The engine runs it BY FILE
PATH (``sys.executable <this file>``), never ``-m dsl41.runner_wrapper``, which would
import the dsl41 package __init__ and its third-party imports.

Purpose: Unix gives one wait() observation of a child's exit status, and if the observer
is down when the child dies, init reaps it and the status is gone. The direct parent, the
one process that cannot miss the observation, writes it durably.

Duties, in order (ss6a Tier 0):

1. Read the spec, the first line of stdin, with unbuffered reads; the same pipe is then the
   lifeline and carries the engine's inputs (DL-575). It moves to a close-on-exec
   descriptor and descriptor 0 reads /dev/null. Own session via setsid() (tolerated if the
   spawner already made us a leader). The command child gets its OWN pgid via
   ``process_group=0`` at spawn, so kill(-pgid) never kills the recorder before it
   records (DL-41a).
2. Open the job's files, then read the pipe once: a ``kill`` line or the EOF already there
   starts no command, and ``status.json`` records the stop (DL-575).
3. Spawn ``<shell> -c <command>`` (default /bin/sh, DL-492) with the DSL41_RUN env tag (base64url JSON: run_id,
   job, run_number, boot_id). The tag is FORENSICS ONLY (DL-41a). The spec's ``env``
   carries the engine's DSL41_COOKIE to the command and its children, and the wrapper
   itself carries none; on Linux the engine reads /proc/<pid>/environ of its own uid's
   processes for it, and a process that carries it is the attempt's, whatever its process
   group (docs/wrapper-protocol.md, DL-580). The group
   leader's identity is the (pid, start-time) tuple, ``proc_start_token`` /
   ``start_tokens_match`` (runner_procid), +/-2s on macOS's 1-second ``ps -o lstart=``,
   tick-exact on Linux.
4. Durably write ``spawn.json`` (run_dir): run/job identity, wrapper and command (pid,
   start-time) tokens, command pgid, boot_id, started_at. Every record uses the same
   liturgy: temp file in the same directory, fsync(file), rename, fsync(directory). The
   run dir must be on a local filesystem (rename-over-NFS has ambiguous crash semantics).
5. Portable event loop: SIGCHLD self-pipe + select over {self-pipe, lifeline}. The pipe is
   also the interpreter's wakeup fd, so a SIGCHLD delivered just before the select still
   wakes it. On EVERY wakeup, whichever descriptor woke it, observe the command's exit,
   then read the lifeline (DL-544). A ``signal`` line sends its signals to the command's
   process, in order, and the command runs on. A ``kill`` line or the EOF stops the
   command (duty 7). An exit seen while the lifeline is still open at that read is the
   command's own: the engine outlived it. The limit: an own exit that the engine's death
   follows before the lifeline read is "parent lost", and the engine's interruption rule
   reruns or holds it (docs/runner-design.md ss7).
6. On child exit with the lifeline open: observe with waitid(WNOWAIT), which narrows the
   observe-to-record hole to a few syscalls, durably write ``status.json``, then reap.
7. On a ``kill`` line or the lifeline's EOF (the parent died, kill -9 included, since the
   kernel closes fds): take an exit already there, looking once more if the first look saw
   none (DL-544), or run the attempt's one stop sequence on the command's group: the
   line's signals five seconds apart, or TERM, grace, KILL for the EOF. The leader stays
   unreaped throughout; after its exit the sequence ends as soon as the group has no live
   member (DL-575). Write ``status.json`` outcome=terminated, cause "kill requested" or
   "parent lost", with the command's end in ``observed``, then reap and exit. Engine death
   thus terminates AND records the jobs with no Linux-only mechanism.

status.json outcomes (frozen in docs/wrapper-protocol.md):
  exited(exit_code) | signaled(signal) -- how the command itself ended: the lifeline was
                                          open at the read after the exit was seen (DL-544);
  terminated(cause, observed)          -- "parent lost": the lifeline was lost at that read;
                                          "kill requested": a `kill` line came first. The
                                          wrapper took the exit into `observed` or stopped
                                          the command (DL-503, DL-544, DL-575);
  spawn_failed(error)                  -- the command's stdin, stdout or stderr could
                                          not be opened, the selected shell could not execute,
                                          or a child limit could not be set (DL-150, DL-492).
The engine maps exited -> raw exit_code through SEM-09 oracle-side; signaled/terminated
-> STATUS TERMINATED (a kill that happened); spawn_failed -> STATUS FAILURE. A missing
status.json is the one thing this process never produces: that absence IS the E7
unobservable case.

The wrapper ignores the signals `_RECORDER_IGNORED` lists: SIGTERM, SIGINT, SIGHUP,
SIGQUIT and the two user signals (DL-229). SIGKILL, SIGABRT, any other terminating signal
the wrapper does not ignore, or machine death silences the recorder, and E7 reports the
run. The DL-41a accepted cases (-9 of the wrapper alone, or of the whole tree at once)
are detected at reconciliation.

Test scaffolding: the DSL41_WRAPPER_TEST_PAUSE env var names comma-separated pause points
({pre_read, pre_spawn, post_spawn_pre_record, post_record, post_observe_pre_lifeline,
post_wait_pre_status, post_status_pre_reap}); the wrapper SIGSTOPs itself at each so the
kill-matrix tests (DL-42 item 8) can freeze it at a phase boundary. pre_read holds it before
it reads its spec line, so a large spec stays in the spawner's buffer (DL-575).
post_observe_pre_lifeline sits between the exit look and the lifeline read and is passed
on every wakeup (DL-544). Absent the variable the hook is inert.
The DL-42 "post-fork pre-exec" boundary is not portably hookable from Python;
post_spawn_pre_record covers it, since both mean "command pid exists, spawn.json does
not".

Wrapper input is frozen in docs/wrapper-protocol.md §2 and §4.6. Unknown keys,
noncanonical run ids, invalid job components, mistyped values and NUL strings refuse
before durable effects; spec version 1 is refused by name as retired (DL-575). Readable
non-object JSON exits 2; malformed JSON or missing required keys exits 1 (DL-444). The
wrapper defaults stdin and grace under §4.6.
Exit 0 notifies a status record; exit 3 reports a spawn or status record that could not be
built or written (DL-229, DL-502).
status.json is the sole outcome channel.

"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import resource
import select
import signal
import subprocess
import sys
import time
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal

# DL-72: the shared process-identity helpers live in a sibling stdlib-only module.
# sys.path[0] is this file's directory under file-path execution, except with
# PYTHONSAFEPATH=1, so the directory is prepended when missing and removed again: this
# file is ALSO imported as a package module (the engine reads __file__ off it), and a
# library must not leave its directory on sys.path, where it would shadow top-level names
# (ir, cli, viz, ...). sys.path ends as CPython handed it, in both modes.
#
# mypy maps the sibling as dsl41.runner_procid and cannot also see it under its top-level
# name, so the TYPE_CHECKING branch names the module mypy knows and keeps the helper calls
# typed in a file that kills processes. The else branch is what runs; the import-graph
# test reads runtime imports only.
_PROCID_DIR = os.path.dirname(os.path.abspath(__file__))
_PROCID_DIR_ADDED = _PROCID_DIR not in sys.path
if _PROCID_DIR_ADDED:
    sys.path.insert(0, _PROCID_DIR)
if TYPE_CHECKING:
    from dsl41.runner_procid import (
        SPEC_VERSION,
        SPOOL_VERSION,
        current_boot_id,
        group_may_have_live_member,
        invocation_tag,
        durable_write_json,
        killpg_quiet,
        proc_start_token,
        utc_now_iso,
    )
else:
    from runner_procid import (  # noqa: E402
        SPEC_VERSION,
        SPOOL_VERSION,
        current_boot_id,
        group_may_have_live_member,
        invocation_tag,
        durable_write_json,
        killpg_quiet,
        proc_start_token,
        utc_now_iso,
    )

if _PROCID_DIR_ADDED:
    sys.path.remove(_PROCID_DIR)

#: how a spawn or a durable record write may fail (DL-151). An embedded NUL in a
#: path or the command makes `os.open`, `subprocess.Popen` and `os.path` raise
#: ValueError, not OSError; either must still leave a `status.json`, because the
#: E7 absence is what this module exists never to produce. The input validator refuses
#: a NUL at the wrapper-protocol ss2 gate; this is the recorder's I/O guard.
_IO_FAILURE = (OSError, ValueError)

#: pause-point env var (test scaffolding, inert in production)
PAUSE_ENV = "DSL41_WRAPPER_TEST_PAUSE"

#: the signals the recorder ignores (wrapper-protocol ss4 duty 2, DL-229):
#: the ones an operator or a tool sends by hand. The command child restores
#: each to its default before exec.
_RECORDER_IGNORED = (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGHUP,
    signal.SIGQUIT,
    signal.SIGUSR1,
    signal.SIGUSR2,
)


# ------------------------------------------------------------------- the shim


#: the `status.json` `outcome` vocabulary (docs/wrapper-protocol.md ss3). This process
#: WRITES these strings; `runner_adapters.outcome_from_status` reads the same name, so a
#: fifth outcome cannot reach the engine unannounced (DL-209).
WrapperOutcome = Literal["exited", "signaled", "terminated", "spawn_failed"]


def _prepare_process_child(limits: tuple[tuple[int, int | None, int | None], ...]) -> None:
    _restore_default_signals()
    for number, soft, hard in limits:
        resource.setrlimit(
            number,
            (
                resource.RLIM_INFINITY if soft is None else soft,
                resource.RLIM_INFINITY if hard is None else hard,
            ),
        )


def _test_pause(point: str) -> None:
    named = os.environ.get(PAUSE_ENV, "")
    if point in {p.strip() for p in named.split(",") if p.strip()}:
        os.kill(os.getpid(), signal.SIGSTOP)


def _observe_exit(child: subprocess.Popen[bytes]) -> dict[str, Any] | None:
    """Observe the child's exit WITHOUT reaping (waitid WNOWAIT + WNOHANG); None while it
    runs, stopped or continued included. Without waitid it falls back to waitpid
    (reap-on-observe), where the observe-to-record hole widens. `_reap` is safe
    afterwards either way: the waitid path leaves a reapable zombie, and the waitpid path
    sets child.returncode."""
    if hasattr(os, "waitid"):
        try:
            info = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return None  # already reaped: only possible after we reaped it
        if info is None or info.si_pid == 0:
            return None
        if info.si_code in (os.CLD_STOPPED, os.CLD_CONTINUED, os.CLD_TRAPPED):
            # macOS reports a stopped child here despite WEXITED, with the stop signal in
            # si_status: the command is alive, not signaled
            return None
        if info.si_code == os.CLD_EXITED:
            return {"outcome": "exited", "exit_code": info.si_status}
        return {"outcome": "signaled", "signal": info.si_status}
    try:
        pid, status = os.waitpid(child.pid, os.WNOHANG)
    except ChildProcessError:
        return None
    if pid == 0:
        return None
    child.returncode = os.waitstatus_to_exitcode(status)  # keep Popen sane
    if os.WIFSIGNALED(status):
        return {"outcome": "signaled", "signal": os.WTERMSIG(status)}
    return {"outcome": "exited", "exit_code": os.WEXITSTATUS(status)}


def _reap(child: subprocess.Popen[bytes]) -> None:
    child.wait()  # zombie after a WNOWAIT observation; immediate if reaped


def _note(text: str) -> None:
    """One line on stderr. `os.write`, not `print`: a buffered line that failed to write would
    fail again when the interpreter flushes stderr at exit, and turn exit 3 into 120. A
    diagnostic that cannot be written changes nothing."""
    with contextlib.suppress(OSError):
        os.write(2, f"runner_wrapper: {text}\n".encode(errors="replace"))


def _read_spec(fd: int) -> tuple[bytes, bytes, bool]:
    """The spec, the pipe's first line, read without a buffer that could swallow what follows
    (DL-575): the bytes before the first newline, the bytes after it, which begin the next
    line, and whether the pipe reached its EOF. The EOF also ends a line."""
    data = bytearray()
    while b"\n" not in data:
        chunk = os.read(fd, 65536)
        if not chunk:
            return bytes(data), b"", True
        data += chunk
    line, _, rest = bytes(data).partition(b"\n")
    return line, rest, False


#: the two inputs a line can carry after the spec (DL-575)
Verb = Literal["signal", "kill"]


def _parse_input(line: bytes) -> tuple[Verb, tuple[int, ...]] | None:
    """One line after the spec: an object with exactly one key, `signal` with a list of signal
    numbers, or `kill` with a list that ends with KILL. The numbers are positive signals of
    this host. Any other line is ignored with one line on stderr (DL-575), a line nested too
    deep for the decoder included."""
    try:
        doc = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        doc = None
    if isinstance(doc, dict) and len(doc) == 1:
        [(verb, numbers)] = doc.items()
        if (
            verb in ("signal", "kill")
            and isinstance(numbers, list)
            and numbers
            and all(_is_wire_int(n) and n > 0 and n in signal.valid_signals() for n in numbers)
            and (verb == "signal" or numbers[-1] == signal.SIGKILL)
        ):
            return verb, tuple(numbers)
    _note(f"input line ignored: {line[:200]!r}")
    return None


class _Channel:
    """The pipe from the engine after the spec: lines of inputs, then its EOF (DL-575). The
    descriptor is nonblocking and close-on-exec; `pending` holds a line that has not ended."""

    def __init__(self, fd: int, pending: bytes, eof: bool) -> None:
        self.fd, self.pending, self.eof = fd, pending, eof

    def read(self) -> list[tuple[Verb, tuple[int, ...]]]:
        """The inputs of the lines that have ended, in order, read without blocking. A line may
        arrive in pieces; the EOF ends the last one. `eof` says when the pipe is at its end."""
        while not self.eof:
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if chunk:
                self.pending += chunk
            else:
                self.eof = True
        *lines, self.pending = self.pending.split(b"\n")
        if self.eof and self.pending:
            lines.append(self.pending)
            self.pending = b""
        return [parsed for line in lines if (parsed := _parse_input(line)) is not None]


#: the record's cause for a stop the pipe's EOF started (DL-503)
LIFELINE_CAUSE: Final = "parent lost"
#: the record's cause for a stop a `kill` line started (DL-575)
KILL_CAUSE: Final = "kill requested"
#: the record's cause when `spawn.json` could not be built or written, the OS error's text,
#: which is opaque, in the braces (DL-502). The one definition of the form: the wrapper
#: formats it, and the engine's spool decoder and its translation match what it derives
#: (DL-582)
SPAWN_RECORD_CAUSE: Final = "spawn record write failed ({}); killed"
_SPAWN_RECORD_HEAD, _, _SPAWN_RECORD_TAIL = SPAWN_RECORD_CAUSE.partition("{}")
_SPAWN_RECORD_FORM: Final = re.compile(
    re.escape(_SPAWN_RECORD_HEAD) + ".*" + re.escape(_SPAWN_RECORD_TAIL), re.S
)


def is_spawn_record_cause(cause: object) -> bool:
    """Whether `cause` is the spawn-record failure in the form `SPAWN_RECORD_CAUSE` writes."""
    return isinstance(cause, str) and _SPAWN_RECORD_FORM.fullmatch(cause) is not None


#: the seconds between the signals of a `kill` line (DL-462)
KILL_RUNG_S: Final = 5.0
#: how often a stop sequence looks at the command's group after the leader's exit: other
#: members' exits give the wrapper no SIGCHLD (DL-575)
GROUP_LOOK_S: Final = 0.1


def _stop_of(
    inputs: list[tuple[Verb, tuple[int, ...]]],
    channel: _Channel,
    leader: int | None,
) -> tuple[str, tuple[tuple[float, int], ...] | None] | None:
    """The stop that `inputs` and the pipe's EOF start, as (cause, the `kill` line's signals
    with their times), or None. The first `kill` line wins over an EOF after it, and later
    lines change nothing. A `signal` line before the stop sends its signals to `leader`, the
    command's process, in order. With no command running (none yet, or its exit seen) or
    after the stop, the line is ignored, and a signal that cannot be sent (EPERM after the
    command took another uid) is skipped; each with one line on stderr (DL-575)."""
    stop: tuple[str, tuple[tuple[float, int], ...] | None] | None = None
    for verb, numbers in inputs:
        if verb == "kill":
            if stop is None:
                stop = KILL_CAUSE, tuple((i * KILL_RUNG_S, n) for i, n in enumerate(numbers))
        elif stop is not None:
            _note(f"signal line ignored: a stop sequence runs ({list(numbers)})")
        elif leader is None:
            _note(f"signal line ignored: no command runs ({list(numbers)})")
        else:
            for number in numbers:
                try:
                    os.kill(leader, number)
                except OSError as exc:
                    _note(f"signal {number} not sent: {exc}")
    if stop is None and channel.eof:
        stop = LIFELINE_CAUSE, None
    return stop


def _signal_group(pgid: int, number: int) -> None:
    """Send `number` to the command's group. Where the group cannot be signalled, the leader
    alone gets it and a failure there is ignored: macOS answers EPERM for a group whose only
    member is the unreaped leader, and the proof of that runs `ps` (DL-502)."""
    try:
        killpg_quiet(pgid, number)
    except OSError:
        with contextlib.suppress(OSError):
            os.kill(pgid, number)


def _wait(self_pipe_r: int, channel: _Channel, timeout_s: float | None, *, chld: bool) -> None:
    """One wait of a stop sequence: until a line, the pipe's EOF, `timeout_s` or, with `chld`,
    a SIGCHLD. After the leader's exit a SIGCHLD ends no wait: the `ps` of a group look raises
    one of its own (macOS). An input changes nothing, since an attempt has one stop sequence;
    a `signal` line is ignored with one line on stderr (DL-575)."""
    watched = [] if channel.eof else [channel.fd]
    if chld:
        watched.append(self_pipe_r)
    ready, _, _ = select.select(watched, [], [], timeout_s)
    _drain(self_pipe_r)
    if channel.fd in ready:
        for verb, numbers in channel.read():
            if verb == "signal":
                _note(f"signal line ignored: a stop sequence runs ({list(numbers)})")


def _stop_sequence(
    child: subprocess.Popen[bytes],
    self_pipe_r: int,
    channel: _Channel,
    plan: tuple[tuple[float, int], ...],
) -> tuple[dict[str, Any], str]:
    """The attempt's one stop sequence (DL-575): each (seconds from the start, signal) of
    `plan` to the command's group, and the command's end with the time its exit was observed.

    The leader stays unreaped throughout, so its pid and its group id cannot pass to another
    process. While the leader lives, a wait ends by its exit (SIGCHLD through the self-pipe)
    or at the next signal's time. After its exit the sequence goes on while the group may hold
    a live member, looking every `GROUP_LOOK_S`, and ends as soon as it holds none. After the
    last signal it waits for the leader's exit alone. Where `os.waitid` is missing (macOS
    before Python 3.13) the observation reaps the leader, which frees its pid and group id:
    there the sequence ends at the leader's exit and signals nothing after it."""
    start = time.monotonic()
    observed: dict[str, Any] | None = None
    ended_at = ""
    for at_s, number in plan:
        while True:
            if observed is None:
                observed, ended_at = _observe_exit(child), utc_now_iso()
            if observed is not None and (
                not hasattr(os, "waitid") or not group_may_have_live_member(child.pid)
            ):
                return observed, ended_at
            remaining = start + at_s - time.monotonic()
            if remaining <= 0:
                break
            if observed is not None:
                remaining = min(remaining, GROUP_LOOK_S)
            _wait(self_pipe_r, channel, remaining, chld=observed is None)
        _signal_group(child.pid, number)
    while observed is None:
        observed, ended_at = _observe_exit(child), utc_now_iso()
        if observed is None:
            _wait(self_pipe_r, channel, None, chld=True)
    return observed, ended_at


def _eof_plan(grace_s: float) -> tuple[tuple[float, int], ...]:
    """The stop sequence of the pipe's EOF: TERM, then KILL after the grace (DL-575)."""
    return ((0.0, signal.SIGTERM), (grace_s, signal.SIGKILL))


def _drain(fd: int) -> None:
    try:
        # main keeps the self-pipe's writer open for the wrapper's lifetime (DL-321).
        while True:
            if not os.read(fd, 4096):
                raise AssertionError("the wrapper's self-pipe writer must remain open")
    except BlockingIOError:
        pass


def _restore_default_signals() -> None:
    """Child-side (post-fork pre-exec) reset. SIG_IGN dispositions are inherited ACROSS
    exec (non-interactive sh keeps them for its children), so without this the command
    would ignore the graceful SIGTERM and every kill would escalate to SIGKILL."""
    for sig in _RECORDER_IGNORED:
        signal.signal(sig, signal.SIG_DFL)


def _is_wire_int(value: object) -> bool:
    """A JSON integer: `true` is not one (DL-151)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _spec_refusal(spec: dict[str, Any]) -> str | None:
    """Frozen wrapper-protocol §2/§4.6 refusal: exit 2 before durable effects (DL-444).

    Non-object JSON, unknown fields, noncanonical run ids, invalid job components,
    mistyped fields and NUL strings refuse. Missing keys retain the §4.6 exit-1 path;
    stdin and grace retain their defaults. `version` must be the integer 2 (`true` and
    `2.0` are refused); version 1 is refused by name as retired, before its `lifeline_fd`
    could read as an unknown field (DL-575). A present `grace_seconds` must be a finite
    number of zero or more; a boolean is not one, and an integer too large for a float is
    out of range (DL-229). A mistyped value fails before `spawn.json` exists."""
    if not isinstance(spec, dict):
        return "spec is not an object"
    version = spec.get("version")
    if _is_wire_int(version) and version == 1:
        return (
            "wrapper input spec version 1 is retired (DL-575): the spec is the first line of"
            " stdin, and stdin is the lifeline"
        )
    if not (_is_wire_int(version) and version == SPEC_VERSION):
        return f"unsupported spec version {version!r}"
    allowed = {
        "version",
        "run_id",
        "job",
        "run_number",
        "command",
        "run_dir",
        "stdout_path",
        "stderr_path",
        "stdin_path",
        "grace_seconds",
        "env",
        "shell",
        "limits",
    }
    unknown = spec.keys() - allowed
    if unknown:
        return f"unknown spec fields: {', '.join(sorted(unknown))}"
    if "run_number" in spec and not _is_wire_int(spec["run_number"]):
        return f"run_number is not an integer: {spec['run_number']!r}"
    for name in ("run_id", "job", "command", "run_dir", "stdout_path", "stderr_path", "stdin_path"):
        if name not in spec or (name == "stdin_path" and spec[name] is None):
            continue
        if not isinstance(spec[name], str) or "\0" in spec[name]:
            return f"{name} is not a string without NUL: {spec[name]!r}"
    if (
        "run_id" in spec
        and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", spec["run_id"]
        )
        is None
    ):
        return f"run_id is not a canonical uuid4: {spec['run_id']!r}"
    if "job" in spec and (
        spec["job"] in ("", ".", "..")
        or os.sep in spec["job"]
        or (os.altsep is not None and os.altsep in spec["job"])
    ):
        return f"job is not one directory component: {spec['job']!r}"
    if "env" in spec and not (
        isinstance(spec["env"], dict)
        and all(
            isinstance(k, str) and isinstance(v, str) and "\0" not in k and "\0" not in v
            for k, v in spec["env"].items()
        )
    ):
        return f"env is not an object of strings: {spec['env']!r}"
    if "shell" in spec and not (
        isinstance(spec["shell"], str)
        and "\0" not in spec["shell"]
        and os.path.isabs(spec["shell"])
    ):
        return f"shell is not an absolute path without NUL: {spec['shell']!r}"
    if "limits" in spec and not (
        isinstance(spec["limits"], list)
        and all(
            isinstance(item, list)
            and len(item) == 3
            and _is_wire_int(item[0])
            and all(value is None or _is_wire_int(value) for value in item[1:])
            for item in spec["limits"]
        )
    ):
        return f"limits is not a list of [resource, soft, hard]: {spec['limits']!r}"
    if "grace_seconds" in spec:
        grace = spec["grace_seconds"]
        refusal = f"grace_seconds is not a finite number of zero or more: {grace!r}"
        if not isinstance(grace, int | float) or isinstance(grace, bool):
            return refusal
        try:
            grace_s = float(grace)  # OverflowError: an integer past float range
        except OverflowError:
            return refusal
        if not (math.isfinite(grace_s) and grace_s >= 0):
            return refusal
    return None


def main() -> int:
    _test_pause("pre_read")
    line, pending, eof = _read_spec(0)
    # duty 1 (DL-575): the pipe stays the lifeline on a close-on-exec descriptor, and
    # descriptor 0 reads /dev/null, so nothing the wrapper starts inherits the pipe
    lifeline_fd = os.dup(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.set_blocking(lifeline_fd, False)
    channel = _Channel(lifeline_fd, pending, eof)
    spec = json.loads(line.decode("utf-8"))
    refusal = _spec_refusal(spec)
    if refusal is not None:
        print(f"runner_wrapper: {refusal}", file=sys.stderr)
        return 2

    # duty 1: own session; tolerate a spawner that already made us a leader
    if os.getsid(0) != os.getpid():
        os.setsid()
    # ss4 duty 2: SIGKILL, SIGABRT, a terminating signal not listed here, or
    # the machine may silence the recorder; E7 then reports the run
    for sig in _RECORDER_IGNORED:
        signal.signal(sig, signal.SIG_IGN)

    # every key read with no default is read now, before any spool record (§4 step 6)
    run_dir: str = spec["run_dir"]
    command: str = spec["command"]
    stdout_path: str = spec["stdout_path"]
    stderr_path: str = spec["stderr_path"]
    identity = {
        "run_id": spec["run_id"],
        "job": spec["job"],
        "run_number": spec["run_number"],
    }
    boot_id = current_boot_id()

    # SIGCHLD self-pipe, registered BEFORE spawning so no exit is missed
    self_pipe_r, self_pipe_w = os.pipe()
    os.set_blocking(self_pipe_r, False)
    os.set_blocking(self_pipe_w, False)

    def _on_chld(_signum: int, _frame: object) -> None:
        try:
            os.write(self_pipe_w, b"x")
        except OSError:
            pass

    signal.signal(signal.SIGCHLD, _on_chld)
    # the handler runs between bytecodes, so a SIGCHLD landing before select() starts
    # would leave the pipe empty and the select asleep with the lifeline open. The wakeup
    # fd writes the signal number into the same pipe at delivery, closing that window. It
    # fires only for a signal with a Python handler, so `_on_chld` stays; the select loops
    # drain the bytes and never read them.
    signal.set_wakeup_fd(self_pipe_w, warn_on_full_buffer=False)

    # the invocation the engine recorded (DSL41_JOB, DSL41_RUN_NUMBER, DSL41_SCHEDULED_AT,
    # DSL41_ATTEMPT): a rerun gets the same values but the attempt (crash spec)
    env = {**os.environ, **spec.get("env", {})}
    env["DSL41_RUN"] = invocation_tag(spec["run_id"], spec["job"], spec["run_number"], boot_id)

    def _open_append_0600(path: str):
        # vendor APPENDS; 0600 at create, since job output may carry anything
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab")

    grace_s = float(spec.get("grace_seconds", 10.0))
    early: tuple[str, tuple[tuple[float, int], ...] | None] | None = None
    _test_pause("pre_spawn")
    try:
        with (
            _open_append_0600(stdout_path) as stdout_f,
            _open_append_0600(stderr_path) as stderr_f,
            open(spec.get("stdin_path") or os.devnull, "rb") as stdin_f,
        ):
            # duty 2 (DL-575): a stop that arrived while the files opened starts no command
            early = _stop_of(channel.read(), channel, None)
            child: subprocess.Popen[bytes] | None = None
            if early is None:
                child = subprocess.Popen(
                    [spec.get("shell", "/bin/sh"), "-c", command],
                    stdin=stdin_f,
                    stdout=stdout_f,
                    stderr=stderr_f,
                    env=env,
                    process_group=0,  # duty 1: the command's OWN pgid, not ours
                    close_fds=True,
                    preexec_fn=partial(
                        _prepare_process_child, spec.get("limits", ())
                    ),  # single-threaded
                )
    except (*_IO_FAILURE, subprocess.SubprocessError) as exc:
        error = str(exc)
        if isinstance(exc, subprocess.SubprocessError):
            error += f"; limits={json.dumps(spec.get('limits', []))}"
        try:
            durable_write_json(
                os.path.join(run_dir, "status.json"),
                {
                    "version": SPOOL_VERSION,
                    **identity,
                    "outcome": "spawn_failed",
                    "error": error,
                    "ended_at": utc_now_iso(),
                },
            )
        except _IO_FAILURE as write_exc:
            print(f"runner_wrapper: spawn AND record failed: {write_exc}", file=sys.stderr)
            return 3
        return 0
    if child is None:
        assert early is not None  # no command: the stop came first
        try:
            durable_write_json(
                os.path.join(run_dir, "status.json"),
                {
                    "version": SPOOL_VERSION,
                    **identity,
                    "outcome": "terminated",
                    "cause": early[0],
                    "observed": None,
                    "ended_at": utc_now_iso(),
                },
            )
        except _IO_FAILURE as exc:
            _note(f"status.json write failed: {exc}")
            return 3
        return 0

    _test_pause("post_spawn_pre_record")
    try:
        # building the record reads process start tokens, which can fail like the write
        # (`ps` cannot run on macOS) while the command already runs (DL-502)
        spawn_record = {
            "version": SPOOL_VERSION,
            **identity,
            "wrapper_pid": os.getpid(),
            "wrapper_start_time": proc_start_token(os.getpid()),
            "command_pid": child.pid,
            "command_pgid": child.pid,
            "command_start_time": proc_start_token(child.pid),
            "boot_id": boot_id,
            "started_at": utc_now_iso(),
        }
        durable_write_json(os.path.join(run_dir, "spawn.json"), spawn_record)
    except _IO_FAILURE as exc:
        # cannot promise observability without the spawn record: end what we started with
        # the EOF's stop sequence, still try to record the outcome, and exit loudly
        # (DL-502, DL-575). Where the group cannot be signalled the leader is signalled
        # alone (`_signal_group`). The stderr line comes last: its failure must not stop
        # the cleanup.
        kill_observed, ended_at = _stop_sequence(child, self_pipe_r, channel, _eof_plan(grace_s))
        _reap(child)
        try:
            durable_write_json(
                os.path.join(run_dir, "status.json"),
                {
                    "version": SPOOL_VERSION,
                    **identity,
                    "outcome": "terminated",
                    "cause": SPAWN_RECORD_CAUSE.format(exc),
                    "observed": kill_observed,
                    "ended_at": ended_at,
                },
            )
        except _IO_FAILURE:
            pass  # absence of status.json IS the E7 signal
        _note(f"spawn record failed: {exc}")
        return 3
    _test_pause("post_record")

    status: dict[str, Any]
    while True:
        ready, _, _ = select.select([self_pipe_r, lifeline_fd], [], [])
        if self_pipe_r in ready:
            _drain(self_pipe_r)
        # duty 5 (DL-544): observe the command's exit, then read the lifeline, on every
        # wakeup, whichever descriptor woke the select. A lifeline still open after the
        # exit was seen means the engine outlived it: the exit is the command's own. A
        # `kill` line or the EOF at that read makes any exit the stop's (DL-503, DL-575).
        observed, ended_at = _observe_exit(child), utc_now_iso()
        _test_pause("post_observe_pre_lifeline")
        stop = _stop_of(channel.read(), channel, child.pid if observed is None else None)
        if stop is not None:
            # duty 7: the parent died (EOF fires even under kill -9) or asked for the kill;
            # the command's end, seen already or caused by the stop sequence, is forensics
            # inside the record
            cause, kill_plan = stop
            if observed is None:
                # DL-544: an exit this look observes is taken and its group is not
                # signalled; a leader that exits after this look can still have its group
                # signalled by the stop sequence
                observed, ended_at = _observe_exit(child), utc_now_iso()
            if observed is None:
                observed, ended_at = _stop_sequence(
                    child, self_pipe_r, channel, kill_plan or _eof_plan(grace_s)
                )
            status = {"outcome": "terminated", "cause": cause, "observed": observed}
            break
        if observed is not None:
            status = observed  # lifeline open: the command's own exit
            break

    _test_pause("post_wait_pre_status")
    try:
        durable_write_json(
            os.path.join(run_dir, "status.json"),
            {"version": SPOOL_VERSION, **identity, **status, "ended_at": ended_at},
        )
    except _IO_FAILURE as exc:
        print(f"runner_wrapper: status.json write failed: {exc}", file=sys.stderr)
        _reap(child)
        return 3
    _test_pause("post_status_pre_reap")
    _reap(child)  # duty 5: record first, reap after
    return 0


if __name__ == "__main__":
    sys.exit(main())
