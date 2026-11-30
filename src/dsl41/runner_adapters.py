"""Runner adapters (ss6/ss6a): the adapter protocols, the CMD wrapper path and the file watcher.

This module belongs to the runner split of DL-74.

Adapter contract (ss6): ``async run(job_ir, run_number, ctx) -> AdapterResult``. An ``int`` is the
RAW exit code (SEM-09/DL-33 classification stays oracle-side), ``Terminated`` reports a kill the
wrapper observed (-> STATUS TERMINATED), and ``Failed`` reports a completion with no raw exit code
(-> STATUS FAILURE with its cause). The file watcher and the fakes keep this contract. Adapters never retry
(the live engine's attempt plan owns CMD retries, DL-485)
and never time out (term_run_time is the oracle's timer). Under VirtualClock an adapter blocks ONLY
through ctx.clock.sleep_until, which makes quiescence decidable (Engine._settle counts live tasks
against pending sleeps). Real adapters run under RealClock, where the loop blocks on real IO and
_settle is a single reaping pass (DL-43 item 5).

Lifecycle (ss6-ss7; DL-41a and DL-42 pin the semantics): LocalCommandAdapter runs every command
under the ss6a Tier-0 wrapper (runner_wrapper.py, spawned BY FILE PATH), and the wrapper's
status.json is the sole outcome channel; the wrapper's exit only notifies the engine to read it.
It is an `ObservedAdapter`: it reports the spool to the attempt tier, which decides the outcome
and stops the command through the wrapper, its `Launch` (spec-wiring 2b, DL-426, DL-576).
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import logging
import os
import resource
import select
import shlex
import stat
import sys
import uuid

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from dsl41.runner_environment import inherited_environment, resolve_streams
from typing import Any, Final, Protocol, cast, get_args, runtime_checkable


from dsl41 import runner_wrapper as _wrapper
from dsl41.runner_wrapper import WrapperOutcome
from dsl41.runtime_policy import (
    LIMIT_RESOURCES,
    NotExec,
    StreamMode,
    job_limits,
    not_exec,
    stream_target,
)
from dsl41.canon import (
    ARTIFACT_FORMAT_VERSION,
    CanonError,
    canonical_bytes,
    decode,
    is_scalar_json,
    is_scalar_string,
    is_wire_int,
    naive_utc,
)
from dsl41.ir import ExecSpec, FwSpec, JobIR
from dsl41.runner_procid import (
    SPEC_VERSION,
    SPOOL_VERSION,
    fsync_dir,
    spool_version_supported,
    write_all,
)
from dsl41.runner_config import FW_DEFAULT_INTERVAL_S, GRACE_TERM_S
from dsl41.runner_clock import Clock, EngineError
from dsl41.runner_ledger import Proof
from dsl41.semantics import FwExistence, fw_existence_immediate
from dsl41.time_watchdog import time_watchdog


#: the ss6a Tier-0 shim, executed by file path, never -m (see its docstring)
_WRAPPER_PATH = Path(_wrapper.__file__)
# JSON-lines buffer cap for every asyncio stream endpoint (control socket both sides). One `status` response is one line covering EVERY job (~220 bytes each), so asyncio's
# 64 KiB default readline() limit overruns at ~300 jobs; 16 MiB clears any plausible estate and
# still bounds a runaway peer. Public because three modules need it (this one, runner_control's
# server AND client) (DL-78).
LINE_LIMIT: int = 2**24


@dataclass
class AdapterContext:
    """What an adapter may touch (ss6): the clock, and in the real domain the run-root layout
    (runs/, logs/). `run_id` is the identity the engine minted for this start and journaled in
    its `dispatch` record (DL-118, PR-36a); the wrapper spec carries it onward, so the WAL, the
    spool and every later reader name ONE key. None lets the adapter mint its own, for a caller
    with no journal behind it."""

    clock: Clock
    run_root: Path | None = None
    run_id: str | None = None
    #: the attempt's spool directory, which the engine names in its `dispatch` record; None
    #: takes the first attempt's (`runs/<job>.<run>/1`, a watch's `runs/<job>.<run>`)
    spool: Path | None = None
    #: the attempt's ordinal in its run, which its `dispatch` record names: only attempt one of
    #: a watch may complete on its first poll under `fw-existence=immediate` (DL-566)
    ordinal: int = 1
    #: the run root's lock proof. The journal re-checks it before every append, and the FW
    #: adapter appends to a spool the journal never sees: an append after the lock was lost is
    #: evidence written by an engine that has lost the root, so this adapter re-proves before
    #: every line (PR-03).
    fence: Proof | None = None
    #: the invocation environment the attempt's `dispatch` record holds; the wrapper spec
    #: carries it to the command (crash spec)
    env: dict[str, str] = field(default_factory=dict)
    paths: dict[str, str | None] | None = None
    startup_env: dict[str, str] | None = None
    shell: str = "/bin/sh"
    site_profile: str | None = None
    std_file_mode: StreamMode = "append"
    #: the applied `engine.job_exec`: a command the `exec` test accepts is composed as `exec
    #: COMMAND` (DL-586)
    job_exec: bool = False


class AttemptObserver(Protocol):
    """What an observed adapter reports about one attempt while its wrapper runs: the attempt
    tier's observations (spec-wiring 2b). Each call returns at once. `spawn_recorded` and
    `status_recorded` get a readable record; `record_refused` a file that is there and does
    not read, which the adapter then treats as no record (DL-582)."""

    def spawn_recorded(self, spawn: SpoolRecord) -> None: ...

    def status_recorded(self, status: SpoolRecord) -> None: ...

    def record_refused(self, read: SpoolRecord) -> None: ...

    def spawn_failed(self, error: str) -> None: ...

    def wrapper_exited(self, spawn: Mapping[str, Any] | None) -> None: ...


@dataclass
class Launch:
    """One observed attempt's wrapper, as the adapter holds it: the one channel to it, the
    decision `release` makes for every way out of a launch (DL-359, DL-575), the lines a stop
    writes (DL-576), and the observer its reports go to."""

    observer: AttemptObserver
    #: the attempt's spool directory, where `spawn.json` appears
    spool: Path | None = None
    proc: asyncio.subprocess.Process | None = None
    #: True once the spec line was handed to the transport
    spec_written: bool = False
    #: the wrapper's stdin while this process holds it: its first line is the spec, and after
    #: it the pipe is the lifeline (DL-575)
    lifeline: asyncio.StreamWriter | None = None
    aborted: bool = False
    #: True once `abort` killed a wrapper that had launched nothing
    killed: bool = False
    #: True from the first time the transport's buffer was seen empty after the spec line, or
    #: from the first readable `spawn.json` (DL-586)
    delivered: bool = False
    #: why the command was not composed as `exec COMMAND`, None when it was: a fact of this
    #: attempt, set when its spec is built, that SEND_SIGNAL's admission reads (DL-586)
    not_exec: NotExec | None = "setting"

    @property
    def spec_sent(self) -> bool:
        """Whether the whole spec line reached the kernel: written, and no byte of it left in
        the transport's buffer. Until then the wrapper cannot hold the line's newline, its last
        byte, so it has launched nothing (DL-359, DL-575). It latches: a line queued after the
        spec never makes it false, so `release` never kills a wrapper whose command runs
        (DL-576). A readable `spawn.json` latches it too, since the wrapper writes the record
        only after it read the spec line: a SEND_SIGNAL line, written only to an attempt whose
        record was seen, then never stands in the buffer before the latch (DL-586). A lifeline this process closed was closed after the line was delivered; a
        killed wrapper got no line."""
        if not self.spec_written or self.killed:
            return False
        if not self.delivered:
            lifeline = self.lifeline
            self.delivered = lifeline is None or lifeline.transport.get_write_buffer_size() == 0
        return self.delivered

    def release(self) -> bool:
        """The one decision on the wrapper's stdin, for every way a launch lets go of it: the
        tier's stop (`abort`), a cancel anywhere in the launch, a failed write and the launch's
        end (DL-359, DL-575). While no byte or not every byte of the spec line reached the
        kernel, the wrapper has launched nothing: it is killed and the transport dropped, so it
        can be reaped at once. Once the whole line reached the kernel the pipe is closed: the
        wrapper starts no command or runs its stop sequence, and records it. True means the
        wrapper was killed."""
        if self.proc is None:
            return False
        if not self.killed and not self.spec_sent:
            self.killed = True
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
            if self.lifeline is not None:
                self.lifeline.transport.abort()  # drops the queued tail; the pipe is gone
                self.lifeline = None
        if self.lifeline is not None:
            self.lifeline.close()
            self.lifeline = None
        return self.killed

    def abort(self) -> None:
        """A stop that writes no line (the tier's `stop`): `release` kills a wrapper that has
        not got its whole spec line, else closes the pipe, and the wrapper starts no command or
        runs its stop sequence, TERM, then KILL after the grace (DL-575, DL-576). A wrapper not
        yet spawned is stopped by the adapter as soon as it exists."""
        self.aborted = True
        self.release()

    def send(self, line: Mapping[str, Any]) -> str | None:
        """Write one line after the spec, a KILLJOB's `kill` line or a SEND_SIGNAL's `signal`
        line, as one write smaller than PIPE_BUF, so the wrapper reads it whole (DL-576, DL-586). The caller writes only once the spec
        line reached the kernel (`spec_sent`). Answers why it was not written, None when it
        was: a line too long for one atomic write, or a wrapper whose pipe is gone (EPIPE). A
        failed write never raises: the transport closes the pipe."""
        data = json.dumps(line, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) >= select.PIPE_BUF:
            return f"the line has {len(data)} bytes, one write takes fewer than {select.PIPE_BUF}"
        lifeline = self.lifeline
        if lifeline is None or lifeline.transport.is_closing():
            return "the wrapper's pipe is closed"
        lifeline.write(data)
        if lifeline.transport.is_closing():
            return "the write failed: the wrapper is gone"
        return None


@runtime_checkable
class ObservedAdapter(Protocol):
    """An adapter whose attempts the attempt tier runs (spec-wiring 2b): it reports what its
    wrapper leaves in the spool through `ctx`'s `Launch`, and the tier decides the outcome."""

    async def observe(
        self, job_ir: JobIR, run_number: int, ctx: AdapterContext, launch: Launch
    ) -> None: ...


@dataclass(frozen=True)
class Terminated:
    """The command was killed and the kill was OBSERVED (wrapper status.json: signaled /
    terminated). The engine injects STATUS TERMINATED, reserved for kills that happened
    (DL-41a item 7)."""

    cause: str


@dataclass(frozen=True)
class Failed:
    """A completion with no raw exit code: spawn failure, or the E7 unobservable case. The engine
    injects STATUS FAILURE with the cause, never anything that could satisfy a success-dependent
    downstream."""

    cause: str


#: every `status.json` outcome the wrapper can write, derived from its own Literal
WRAPPER_OUTCOMES: Final[frozenset[str]] = frozenset(get_args(WrapperOutcome))

#: int = RAW exit code (SEM-09/DL-33 verdict stays oracle-side)
AdapterResult = int | Terminated | Failed


class JobAdapter(Protocol):
    """ss6 adapter protocol; the module docstring carries the contract."""

    async def run(self, job_ir: JobIR, run_number: int, ctx: AdapterContext) -> AdapterResult: ...


class FakeAdapter:
    """ss6: scripted ``(job, run_number) -> (duration_s, exit_code)``; default instant success.

    A ``None`` entry (per run in the script, per job via ``park``, or estate-wide via
    ``default=None``) makes the run INERT: the task parks on a sleep at datetime.max, which no
    real horizon reaches, so the SCRIPT drives completions via injected STATUS. The bisimulation
    harness runs the estate-wide mode; rehearse scenarios use scripted entries and ``park`` for
    jobs, file watchers above all, that must not fire. ``job_default`` is a per-job completion
    used when no script entry matches and the job is not parked: the cadence check synthesizes
    each job's exit from its own SEM-09 boundary there, because the global exit-0 default is a
    FAILURE under a ``fail_codes`` that lists 0 (DL-184). Precedence: script entry, park,
    job_default, default."""

    def __init__(
        self,
        script: Mapping[tuple[str, int], tuple[float, int] | None] | None = None,
        *,
        default: tuple[float, int] | None = (0.0, 0),
        park: Collection[str] = (),
        job_default: Mapping[str, tuple[float, int] | None] | None = None,
    ) -> None:
        self.script = dict(script or {})
        self.default = default
        self.park = frozenset(park)
        self.job_default = dict(job_default or {})

    async def run(self, job_ir: JobIR, run_number: int, ctx: AdapterContext) -> int:
        key = (job_ir.name, run_number)
        if key in self.script:
            entry = self.script[key]
        elif job_ir.name in self.park:
            entry = None
        elif job_ir.name in self.job_default:
            entry = self.job_default[job_ir.name]
        else:
            entry = self.default
        if entry is None:
            await ctx.clock.sleep_until(datetime.max)
            raise AssertionError("inert park elapsed: horizon reached datetime.max")
        duration_s, exit_code = entry
        await ctx.clock.sleep_until(ctx.clock.now() + timedelta(seconds=duration_s))
        return exit_code


#: the wrapper's two spool files (docs/wrapper-protocol.md ss3)
SPAWN_FILE: Final = "spawn.json"
STATUS_FILE: Final = "status.json"
#: each file's time field: incidental evidence, dropped when it fails its check (DL-582)
_TIME_FIELDS: Final[Mapping[str, str]] = {SPAWN_FILE: "started_at", STATUS_FILE: "ended_at"}
#: the stop causes the wrapper writes on a `terminated` record besides the spawn-record failure
_STOP_CAUSES: Final = (_wrapper.LIFELINE_CAUSE, _wrapper.KILL_CAUSE)
#: the process identity of `spawn.json`: positive integers, and the opaque start tokens
#: (DL-582)
_SPAWN_PIDS: Final = ("wrapper_pid", "command_pid", "command_pgid")
_SPAWN_TOKENS: Final = ("wrapper_start_time", "command_start_time")
#: the largest exit code a process can report
_EXIT_MAX: Final = 255
#: the most of a dropped value the engine's log shows
_SHOWN: Final = 80


@dataclass(frozen=True)
class SpoolRecord:
    """One spool file of an attempt, read once and decoded (DL-582). Three answers, never two:
    absent (no file, both fields None), readable (`record`, a record of this attempt in a
    version this build reads) and refused (`refused` says why: a file is there and it is not
    that). A readable record whose time field is missing or failed its check has none; `dropped`
    holds the field and the value as the log shows it, None for a missing one."""

    name: str
    record: dict[str, Any] | None = None
    refused: str | None = None
    dropped: tuple[tuple[str, str | None], ...] = ()

    @property
    def dropped_fields(self) -> tuple[str, ...]:
        """The names of the fields `dropped` holds."""
        return tuple(field for field, _ in self.dropped)

    def lines(self, attempt: str, kind: str | None = None) -> list[str]:
        """The engine's log lines for the dropped fields of attempt `attempt`'s record, one per
        field. `kind` is the outcome a `status.json` gave, None for none or a late record: the
        journal's time is the end of a completion, and an interruption's end is unknown."""
        tail = {"natural": "the journal's time", "spawn_failed": "the journal's time"}.get(
            kind or "", "unknown" if kind is not None else ""
        )
        return [
            f"dsl41: {attempt}: {self.name} {field} "
            + ("is missing" if shown is None else f"{shown} is not a timestamp")
            + ": dropped"
            + (f", so the attempt's end is {tail}" if field == "ended_at" and tail else "")
            + " (DL-582)"
            for field, shown in self.dropped
        ]

    def refusal(self, attempt: str) -> str:
        """The engine's log line for a refused file that gives no quarantine: a `spawn.json`
        costs the start time and the pid, a `status.json` reads as no record (DL-582)."""
        what = (
            "the start time and pid are unknown"
            if self.name == SPAWN_FILE
            else ("it is read as no record")
        )
        return f"dsl41: {attempt}: {self.refused}: {what} (DL-582)"


def read_spool_record(
    spool: Path, name: str, *, run_id: str, job: str, run_number: int
) -> SpoolRecord:
    """Open `name` in `spool` once and decode the bytes that were read
    (`decode_spool_record`). No file is absent; any other failed open or read refuses. The
    wrapper writes each file by a rename (docs/wrapper-protocol.md ss3), so a read sees no
    file or the whole of one: a file that does not decode is damaged, never one in writing."""
    try:
        fd = os.open(spool / name, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return SpoolRecord(name)
    except OSError as exc:
        return SpoolRecord(name, refused=f"{name} unreadable: {exc.strerror or exc}")
    try:
        chunks: list[bytes] = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
    except OSError as exc:
        return SpoolRecord(name, refused=f"{name} unreadable: {exc.strerror or exc}")
    finally:
        os.close(fd)
    return decode_spool_record(
        name, b"".join(chunks), run_id=run_id, job=job, run_number=run_number
    )


def decode_spool_record(
    name: str, data: bytes, *, run_id: str, job: str, run_number: int
) -> SpoolRecord:
    """The one decoder of the wrapper's spool records, for every reader of the engine: the
    adapter, the restart's catch-up and the offline history (docs/wrapper-protocol.md ss3,
    DL-582).

    A record is readable when it names this attempt (`run_id` and `job` equal, `run_number`
    the same wire integer, DL-118), in a version this build reads (DL-151), and the fields its
    kind defines are present and sound: in `spawn.json` the process identity
    (`_spawn_fields`), in `status.json` the fields its outcome defines (`_status_fields`). The
    readable record is built from those fields alone, with the identity, the version and a
    time that passed its check: nothing else in the file reaches a reader. Any other file is
    refused: bytes that are not strict UTF-8 JSON (`json.loads` on bytes would take UTF-16 and
    UTF-32, DL-229), any error of the JSON layer (an integer too long to convert included), a
    value that is not an object, a string no record can keep (an unpaired surrogate, PR-10a).
    A `started_at` or `ended_at` that is missing, or is not an aware ISO 8601 timestamp, is
    dropped: the wrapper always writes both."""

    def refuse(why: str) -> SpoolRecord:
        return SpoolRecord(name, refused=f"{name} {why}")

    try:
        loaded = json.loads(data.decode("utf-8"))
        scalar = is_scalar_json(loaded)
    except (ValueError, RecursionError):  # UnicodeDecodeError and JSONDecodeError among them
        return refuse("is not JSON text in UTF-8")
    if not isinstance(loaded, dict):
        return refuse("is not a JSON object")
    if not scalar:
        return refuse("holds a string that is not Unicode text (PR-10a)")
    if not spool_version_supported(loaded):
        return refuse(
            f"has version {loaded['version']!r}; this build reads version {SPOOL_VERSION} (DL-151)"
        )
    if loaded.get("run_id") != run_id:
        return refuse(
            f"reports run_id {loaded.get('run_id')!r} but the dispatch record bound {run_id!r}"
            " (DL-118)"
        )
    number = loaded.get("run_number")
    if loaded.get("job") != job or not (is_wire_int(number) and number == run_number):
        return refuse(
            f"names job {loaded.get('job')!r} run {number!r}, not this attempt's {job!r} run"
            f" {run_number} (DL-118)"
        )
    fields = _status_fields(loaded) if name == STATUS_FILE else _spawn_fields(loaded)
    if isinstance(fields, str):
        return refuse(fields)
    record = {key: loaded[key] for key in ("version",) if key in loaded}
    record |= {"run_id": run_id, "job": job, "run_number": run_number, **fields}
    field = _TIME_FIELDS[name]
    if field in loaded and _is_spool_time(loaded[field]):
        return SpoolRecord(name, record | {field: loaded[field]})
    shown = None if field not in loaded else repr(loaded[field])
    if shown is not None and len(shown) > _SHOWN:
        shown = shown[: _SHOWN - 1] + "…"
    return SpoolRecord(name, record, dropped=((field, shown),))


def _end_fields(end: Mapping[str, Any], what: str) -> dict[str, Any] | str:
    """A command's end, the record itself or a `terminated` record's `observed`, as the fields
    its outcome defines, or why it is not one the wrapper writes: `exited` with an integer
    `exit_code` from 0 to 255, or `signaled` with a positive integer `signal`. A boolean is
    not an integer."""
    outcome = end.get("outcome")
    if outcome == "exited":
        code = end.get("exit_code")
        if is_wire_int(code) and 0 <= code <= _EXIT_MAX:
            return {"outcome": outcome, "exit_code": code}
        return f"has {what}exit_code {code!r}, not an integer from 0 to {_EXIT_MAX}"
    if outcome == "signaled":
        sig = end.get("signal")
        if is_wire_int(sig) and sig > 0:
            return {"outcome": outcome, "signal": sig}
        return f"has {what}signal {sig!r}, not a positive integer"
    return f"has {what}outcome {outcome!r}, which the wrapper does not write"


def _status_fields(status: Mapping[str, Any]) -> dict[str, Any] | str:
    """The fields a `status.json` that names its attempt defines for its outcome, or why they
    do not give one (DL-582). `exited` and `signaled` are a command's end (`_end_fields`).
    `spawn_failed` has an `error`, any value, kept as the text it becomes. `terminated` has a
    cause the wrapper writes (`runner_wrapper`'s own definitions), since dropping a cause would
    turn an interruption into a natural end, and an `observed` that is a command's end, or null
    for a stop before the launch; the spawn-record failure comes after the launch, so its
    `observed` is never null."""
    outcome = status.get("outcome")
    if outcome in ("exited", "signaled"):
        return _end_fields(status, "")
    if outcome == "spawn_failed":
        if "error" not in status:
            return "has no error on a spawn_failed record"
        return {"outcome": outcome, "error": status["error"]}
    if outcome != "terminated":
        return f"has outcome {outcome!r}, which the wrapper does not write"
    cause = status.get("cause")
    launched = _wrapper.is_spawn_record_cause(cause)
    if cause not in _STOP_CAUSES and not launched:
        return f"has cause {cause!r} on a terminated record, which the wrapper does not write"
    if "observed" not in status:
        return "has no observed end on a terminated record"
    observed = status["observed"]
    if observed is None:
        if launched:
            return "has a null observed end with a cause the wrapper writes after the launch"
        return {"outcome": outcome, "cause": cause, "observed": None}
    if not isinstance(observed, Mapping):
        return f"has observed {observed!r}, not a command's end"
    end = _end_fields(observed, "observed ")
    if isinstance(end, str):
        return end
    return {"outcome": outcome, "cause": cause, "observed": end}


def _spawn_fields(spawn: Mapping[str, Any]) -> dict[str, Any] | str:
    """The process identity of a `spawn.json` that names its attempt, or why it is not one
    (DL-582): every key the wrapper always writes there. Three positive integer pids, the
    command leading its own group; two start tokens, each a string or null, opaque; the boot
    id, a string, `unknown` included."""
    for key in _SPAWN_PIDS:
        if not (is_wire_int(spawn.get(key)) and spawn[key] > 0):
            return f"has {key} {spawn.get(key)!r}, not a positive integer"
    if spawn["command_pgid"] != spawn["command_pid"]:
        return "has a command_pgid that is not its command_pid"
    for key in _SPAWN_TOKENS:
        if key not in spawn:
            return f"has no {key}"
        if not (spawn[key] is None or isinstance(spawn[key], str)):
            return f"has {key} {spawn[key]!r}, not a string or null"
    if not isinstance(spawn.get("boot_id"), str):
        return f"has boot_id {spawn.get('boot_id')!r}, not a string"
    return {key: spawn[key] for key in (*_SPAWN_PIDS, *_SPAWN_TOKENS, "boot_id")}


def _is_spool_time(value: object) -> bool:
    """Whether a spool time field reads as a time: an ISO 8601 string with a date, a time and
    a zone, which `canon.naive_utc` turns into the journal's naive UTC. A date alone or a wall
    time with no zone is not one. A valid instant in the future is."""
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value)
        naive_utc(stamp)
    except (ValueError, OverflowError):
        return False
    return stamp.utcoffset() is not None


def outcome_from_status(status: dict[str, Any]) -> AdapterResult:
    """Map a wrapper status.json record (docs/wrapper-protocol.md ss3) to an adapter result.
    Shared by the live adapter path and reconciliation, so live and resumed runs agree on the same
    record. A malformed record maps to FAILURE with a truthful cause, never to anything that could
    satisfy a success-dependent downstream."""
    outcome = status.get("outcome")
    if not isinstance(outcome, str) or outcome not in WRAPPER_OUTCOMES:
        # the vocabulary is the wrapper's (DL-209); an outcome outside it is refused. The
        # isinstance guard is load-bearing: `outcome` comes from a decoded status.json, where it
        # can be a list or a dict, and a set membership test on an unhashable value raises
        return Failed(f"unrecognized status record outcome {outcome!r}")
    if outcome == "exited":
        exit_code = status.get("exit_code")
        # `true` is no exit code: the engine refuses a boolean as one (DL-554)
        if isinstance(exit_code, int) and is_wire_int(exit_code):
            return exit_code
        return Failed(f"malformed status record: outcome 'exited' with exit_code={exit_code!r}")
    if outcome == "signaled":
        sig = status.get("signal")
        cause = (
            f"killed by signal {sig}" if isinstance(sig, int) else "killed by signal (unrecorded)"
        )
        # PENDING: E8 -- an EXTERNAL signal death (engine alive, no oracle kill decision) maps
        # to TERMINATED per the DL-41a recorded-signal reading. The vendor's status definition
        # names the UNIX kill command among what makes a job TERMINATED (DL-226). Open: recorded
        # intent versus wait status (the trap-TERM live test), and signal deaths no operator
        # sent (segfault, OOM kill).
        return Terminated(cause)
    if outcome == "terminated":
        return Terminated(str(status.get("cause", "terminated")))
    return Failed(f"spawn failed: {status.get('error')}")  # the fourth outcome


def status_payload(result: AdapterResult, *, where: str) -> dict[str, object]:
    """One adapter result as the STATUS input's payload fields (ss4).

    The live path and the resume ladder share this one body, so an addition to `AdapterResult`
    reaches both surfaces or neither (DL-145): an unrecognised result is refused, never turned
    into a FAILURE that fabricates a fate for a run nobody read.

    `where` is what the caller puts before "returned"; the two callers hold different halves of
    the run's name."""
    if isinstance(result, Terminated):
        # a kill that was observed to happen (DL-41a item 7)
        return {"status": "TERMINATED", "cause": result.cause}
    if isinstance(result, Failed):
        return {"status": "FAILURE", "cause": result.cause}
    if isinstance(result, int):
        # raw exit code only: the SEM-09/DL-33 verdict stays oracle-side
        return {"exit_code": result}
    raise EngineError(f"{where} returned {result!r}")


def _build_run_spec(
    job_ir: JobIR,
    run_number: int,
    ctx: AdapterContext,
    *,
    grace_seconds: float,
) -> tuple[Path, dict[str, Any]]:
    """Build the live CMD wrapper input (ss6a, DL-492, DL-575). With `engine.job_exec` on, a
    command the `exec` test accepts is composed as `exec COMMAND`; every other command is
    composed as written (DL-586)."""
    # wire_from_profile gives the live CMD adapter a run root (spec-wiring 2b).
    assert ctx.run_root is not None
    spec_ir = job_ir.exec_
    # CMD lowering requires an ExecSpec; restart re-lowers the catalog (DL-07).
    assert isinstance(spec_ir, ExecSpec)
    # DL-494: lowering guarantees that every job name is one directory component.
    if os.sep in job_ir.name or "\0" in job_ir.name or job_ir.name in (".", ".."):
        raise AssertionError(f"job name {job_ir.name!r} must be one directory component")
    # DL-492: profile failure exits the whole script. PENDING: E5 vendor parity.
    command = "; ".join(
        [
            *(
                f". {shlex.quote(profile)} || exit $?"
                for profile in (ctx.site_profile, spec_ir.profile)
                if profile is not None
            ),
            spec_ir.command
            if not_exec(ctx.job_exec, spec_ir.command)
            else f"exec {spec_ir.command}",
        ]
    )
    run_dir = (
        ctx.spool
        if ctx.spool is not None
        else ctx.run_root / "runs" / f"{job_ir.name}.{run_number}" / "1"
    )
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir()  # a collision is a bug: an attempt's directory is made once
    fsync_dir(run_dir)
    fsync_dir(run_dir.parent)  # the run's and the runs dir are fsync'd at creation
    fsync_dir(run_dir.parent.parent)
    (ctx.run_root / "logs").mkdir(parents=True, exist_ok=True)
    inherited = inherited_environment(os.environ if ctx.startup_env is None else ctx.startup_env)
    paths = ctx.paths
    if paths is None:
        out, err = default_log_paths(job_ir.name, run_number, ctx.run_root)
        paths, _ = resolve_streams(
            job_ir,
            {**inherited, **ctx.env},
            cwd=Path.cwd(),
            defaults={"std_out_file": str(out), "std_err_file": str(err)},
        )
    spec = {
        "version": SPEC_VERSION,
        # the engine's mint when there is one (PR-36a); the local fallback covers only a caller
        # with no journal (AdapterContext). `is None`, not falsy: an empty-string id, which the
        # journal gates refuse, must fail loudly downstream
        "run_id": ctx.run_id if ctx.run_id is not None else str(uuid.uuid4()),
        "job": job_ir.name,
        "run_number": run_number,
        "command": command,
        "shell": ctx.shell,
        "run_dir": str(run_dir),
        "stdout_path": paths["std_out_file"],
        "stderr_path": paths["std_err_file"],
        "stdin_path": paths["std_in_file"],
        "grace_seconds": grace_seconds,
    }
    limits = job_limits(job_ir)
    if limits:
        spec["limits"] = [
            [getattr(resource, LIMIT_RESOURCES[item.resource][0]), item.soft, item.hard]
            for item in limits
        ]
    if ctx.env:
        spec["env"] = dict(ctx.env)
    return run_dir, spec


def _prepare_output_files(
    job_ir: JobIR, spec: Mapping[str, Any], mode: StreamMode = "append"
) -> None:
    """Prepare explicit regular-file outputs under the selected mode (DL-460, DL-492)."""
    for attribute, key in (("std_out_file", "stdout_path"), ("std_err_file", "stderr_path")):
        text = getattr(job_ir.exec_, attribute)
        if text is None or stream_target(job_ir.name, attribute, text, mode)[1] != "truncate":
            continue
        with time_watchdog(f"opening {job_ir.name} {attribute} {spec[key]}"):
            try:
                fd = os.open(
                    spec[key],
                    os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
                    0o600,
                )
            except OSError:
                continue
            try:
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    os.ftruncate(fd, 0)
            finally:
                os.close(fd)


class LocalCommandAdapter:
    """ss6 CMD adapter, an `ObservedAdapter`: spawn the ss6a Tier-0 wrapper, await it, report
    spawn.json and status.json, the sole outcome channel. No retries (the engine's attempt
    plan owns them, DL-485), no timeouts (term_run_time is the oracle's timer), no classification.

    Explicit outputs use the applied default mode; > truncates and >> appends.
    Unset outputs always append to <run_root>/logs/<job>.<run_number>.{out,err}.
    The wrapper opens streams before the shell starts (DL-460, DL-492).
    The script joins the site profile, job profile and verbatim command with semicolons
    on one line. Each profile part exits on failure. Profiles cannot rewrite the command
    through aliases; their exports reach every command part (DL-492). With `engine.job_exec`
    on, a command the `exec` test accepts is joined as `exec COMMAND`, so the program is the
    job's process; the launch keeps that fact for SEND_SIGNAL (DL-586). The selected shell
    runs it with -c; the child applies job limits before exec.
    PENDING: E5 vendor parity for profile failure.

    The attempt tier stops the command through the wrapper (`Launch.abort`, `Launch.send`,
    DL-576). `Launch.release` decides for every way out of a launch: before the whole spec line
    reached the kernel it SIGKILLs the wrapper, which has launched nothing, and after it it
    closes the pipe. The wrapper's stdin is its
    one channel: the spec line, then the lifeline (DL-575). Its write end lives in this
    process ONLY and is closed in a finally: engine death EOFs every wrapper (tethered
    semantics, ss6a)."""

    def __init__(self, *, grace_seconds: float = GRACE_TERM_S) -> None:
        self.grace_seconds = grace_seconds

    async def observe(
        self, job_ir: JobIR, run_number: int, ctx: AdapterContext, launch: Launch
    ) -> None:
        """Run one attempt under the wrapper for the attempt tier (spec-wiring 2b): report
        `spawn.json` when it appears, then the wrapper's `status.json`, a failed spawn, or a
        wrapper that exited with no record. The tier stops the command through `launch` and
        decides the outcome; this method only observes. Every spool record must name this
        attempt's run id (DL-118).

        Cancelled, the engine is leaving: `Launch.release` kills a wrapper that has not got
        its whole spec line, which is reaped at once, or closes the lifeline, so the wrapper
        ends its command and records it as at engine death, and the wait for that is bounded."""
        run_dir, spec = _build_run_spec(job_ir, run_number, ctx, grace_seconds=self.grace_seconds)
        assert isinstance(job_ir.exec_, ExecSpec)  # `_build_run_spec` asserts it first
        launch.not_exec = not_exec(ctx.job_exec, job_ir.exec_.command)
        if not launch.aborted:
            try:
                _prepare_output_files(job_ir, spec, ctx.std_file_mode)
            except OSError as exc:
                launch.observer.spawn_failed(f"output preparation failed: {exc}")
                return
        try:
            # the marker is in the spec's `env`, for the command alone: the wrapper carries
            # none, so no scan for it finds a wrapper (DL-580)
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(_WRAPPER_PATH),
                    stdin=asyncio.subprocess.PIPE,
                    env=inherited_environment(
                        os.environ if ctx.startup_env is None else ctx.startup_env
                    ),
                )
            except OSError as exc:
                launch.observer.spawn_failed(f"wrapper spawn failed: {exc}")
                return
            launch.proc = proc
            assert proc.stdin is not None
            launch.lifeline = proc.stdin  # the one channel to the wrapper (DL-575)
            if launch.aborted:
                # a stop before the wrapper existed: no byte of the spec is written (DL-359)
                launch.release()
                await proc.wait()
                launch.observer.wrapper_exited(None)
                return
            try:
                # one line: JSON escapes every newline inside a string (DL-575)
                proc.stdin.write(json.dumps(spec).encode("utf-8") + b"\n")
                launch.spec_written = True
                await proc.stdin.drain()
            except OSError as exc:
                # the wrapper left before it read its spec; a stop's kill drops the transport,
                # so it never ends here
                launch.release()
                await proc.wait()
                launch.observer.spawn_failed(f"wrapper spawn failed: {exc}")
                return
            if launch.aborted:
                launch.abort()  # the stop came while the spec was on its way
            await self._watch(run_dir, spec, proc, launch)
        except asyncio.CancelledError:
            # the engine is leaving: a wrapper killed by `release` is reaped at once; one that
            # holds its spec line ends its command at the closed lifeline, in a bounded wait
            if launch.proc is not None:
                exited = asyncio.ensure_future(launch.proc.wait())
                bound = None if launch.release() else self.grace_seconds + SPOOL_EXIT_MARGIN_S
                await asyncio.wait({exited}, timeout=bound)
            raise
        finally:
            launch.release()

    async def _watch(
        self,
        run_dir: Path,
        spec: Mapping[str, Any],
        proc: asyncio.subprocess.Process,
        launch: Launch,
    ) -> None:
        """Poll for `spawn.json` while the wrapper runs, then read its record: each poll and the
        record are one read of the file (`read_spool_record`, DL-582). A `spawn.json` that does
        not read is read again at the next poll; the wrapper writes it once, so one that still
        does not read at the wrapper's exit is refused. A `status.json` that does not read is
        refused and the attempt goes on as one whose wrapper left no record."""
        exited = asyncio.ensure_future(proc.wait())
        spawn: SpoolRecord | None = None

        def read(name: str) -> SpoolRecord:
            return read_spool_record(
                run_dir,
                name,
                run_id=str(spec["run_id"]),
                job=str(spec["job"]),
                run_number=int(spec["run_number"]),
            )

        def post_spawn() -> SpoolRecord:
            nonlocal spawn
            seen = read(SPAWN_FILE)
            if seen.record is not None:
                spawn = seen
                # the wrapper writes `spawn.json` only after it read its whole spec line, so a
                # line written to the attempt from now on can never make `release` kill the
                # wrapper of a command that runs (DL-575, DL-586)
                launch.delivered = True
                launch.observer.spawn_recorded(seen)
            return seen

        while spawn is None and not exited.done():
            if post_spawn().record is None:
                await asyncio.wait({exited}, timeout=SPOOL_POLL_S)
        await asyncio.wait({exited})
        if spawn is None:
            last = post_spawn()  # before the record, as the chart needs
            if last.refused is not None:
                launch.observer.record_refused(last)
        status = read(STATUS_FILE)
        if status.record is not None:
            launch.observer.status_recorded(status)
            return
        if status.refused is not None:
            launch.observer.record_refused(status)
        launch.observer.wrapper_exited(None if spawn is None else spawn.record)


#: how often an observed attempt's spool is read for `spawn.json` while its wrapper runs
SPOOL_POLL_S: Final = 0.05
#: what a leaving engine waits for a wrapper beyond its grace, once the lifeline is closed
SPOOL_EXIT_MARGIN_S: Final = 5.0


def default_log_paths(job: str, run_number: int, run_root: Path) -> tuple[Path, Path]:
    """Where a CMD run's output goes when the job names no file of its own:
    `<run_root>/logs/<job>.<run_number>.{out,err}`.

    It is separate from `job_log_paths` because `retention.py` needs the CONVENTION without a
    `JobIR`, and one spelling keeps the two readers agreeing (DL-135)."""
    logs_dir = run_root / "logs"
    return (logs_dir / f"{job}.{run_number}.out", logs_dir / f"{job}.{run_number}.err")


def job_log_paths(job_ir: JobIR, run_number: int, run_root: Path) -> tuple[str, str]:
    """Unexpanded explicit log names or the default convention.

    Dispatch uses `resolve_streams`; status reads its durable paths (DL-447).
    """
    out = err = None
    if isinstance(job_ir.exec_, ExecSpec):
        out, err = job_ir.exec_.std_out_file, job_ir.exec_.std_err_file
    fallback_out, fallback_err = default_log_paths(job_ir.name, run_number, run_root)
    return (out or str(fallback_out), err or str(fallback_err))


#: the FW adapter's append-only spool, one line per poll (period-model ss3.5)
WATCH_LOG = "watch.jsonl"

#: Two stable qualifying observations complete a watch: equal size for exact paths (DL-258),
#: or equal five-field samples per pathname in sampled runs (DL-461, DL-467).
#: Replay derives the same count.
FW_STABLE_POLLS = 2


@dataclass(frozen=True)
class WatchLog:
    """`watch.jsonl` folded (period-model ss3.5): what a watch has observed, derived from the log,
    not from a live adapter's memory.

    The fold is a pure function of a PREFIX of the log, and `watch_seq` names the prefix; `at <= T`
    is not a unique log position, so an audit replaying the START input reads the same progress
    (`previous_size=10`, `null`, or a completed watch) the seal carries."""

    run_id: str | None
    start_at: datetime
    #: the last poll's line, or None when only the `start` line is durable
    last_at: datetime | None
    size: int | None
    qualifying: bool
    stable_polls: int
    #: the count of durable lines (period-model ss3.5's `watch_seq`)
    watch_seq: int
    pattern: PatternWatchProgress | None = None

    @property
    def complete(self) -> bool:
        """The last durable line is a COMPLETING observation: the watch is over, whether or not the
        engine lived to say so (PR-34a)."""
        return (
            self.pattern.complete
            if self.pattern is not None
            else self.stable_polls >= FW_STABLE_POLLS
        )

    def next_poll_at(self, interval_s: int) -> datetime:
        """period-model ss3.5: after `start` and no poll line, `start.at` (the first poll is
        immediate); after a poll line, `poll.at + interval`."""
        if self.last_at is None:
            return self.start_at
        return self.last_at + timedelta(seconds=interval_s)


def read_watch_log(run_dir: Path) -> WatchLog | None:
    """Fold a run directory's `watch.jsonl`, or None when the watch has not been dispatched (no
    file, or no `start` line yet).

    A torn FINAL line is dropped: the append is write-ahead, so the progress it would have
    recorded never happened. A torn INTERIOR line is corruption and raises."""
    path = run_dir / WATCH_LOG
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        # EACCES/EIO is a log that EXISTS and cannot be read; "undispatched" would re-dispatch a
        # live watch over unreadable evidence
        raise EngineError(f"{path}: unreadable: {exc}") from exc
    lines = raw.split(b"\n")
    trailing = lines.pop() if lines and lines[-1] == b"" else None
    records: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        if not line:
            raise EngineError(f"{path}: empty interior line {index + 1}")
        if index == len(lines) - 1 and trailing is None and not _is_json(line):
            break  # torn final append: the poll it recorded never landed
        try:
            record = decode(line)
        except CanonError as exc:
            # a COMPLETE line the ss3.2 ingress refuses (an unimplemented artifact_format_version
            # (PR-08d), a lone surrogate) is not a torn one; dropping it would delete evidence a
            # future binary wrote, so it refuses loudly wherever it sits
            raise EngineError(f"{path}: line {index + 1}: {exc}") from exc
        if not isinstance(record, dict):
            raise EngineError(f"{path}: line {index + 1} is not an object")
        records.append(record)
    if not records:
        return None
    for position, record in enumerate(records, start=1):
        # required, not implemented-if-present: `decode` passes an absent version, and an
        # unversioned line is unsupported evidence (PR-08d)
        if record.get("artifact_format_version") != ARTIFACT_FORMAT_VERSION:
            raise EngineError(
                f"{path}: line {position} carries artifact_format_version"
                f" {record.get('artifact_format_version')!r}"
            )
    start = records[0]
    if start.get("kind") != "start":
        # a log whose first line is not `start` was not written by this adapter: period-model
        # ss3.5 makes the start line a dispatched watch's first durable act, so anything else is
        # corruption or a foreign writer. It raises, since None means "not dispatched" and would
        # re-dispatch over a stranger's log
        raise EngineError(f"{path}: first line is {start.get('kind')!r}, not 'start'")
    run_id = start.get("run_id")
    if run_id is not None and not isinstance(run_id, str):
        raise EngineError(f"{path}: start line run_id is not a string or null")
    last: dict[str, Any] | None = None
    derived_stable = 0
    previous_size: int | None = None
    pattern: PatternWatchProgress | None = None
    for position, record in enumerate(records[1:], start=2):
        # every later line is a poll of THIS watch, in full: a line of an unknown kind, a foreign
        # run_id or a malformed field is evidence the fold cannot hold, and a poll naming another
        # run never completes this one (DL-118)
        if record.get("run_id") != run_id:
            raise EngineError(
                f"{path}: line {position} names run_id {record.get('run_id')!r}"
                f" but the start line named {run_id!r}"
            )
        if record.get("kind") == "sample":
            _watch_at(path, record)
            # DL-461: scalar history closes the first-poll window but cannot supply samples.
            if pattern is None:
                pattern = PatternWatchProgress(polls=position - 2)
            pattern = fold_pattern_poll(pattern, _watch_files(path, record), immediate=False)
            last = record
            continue
        if record.get("kind") != "poll" or pattern is not None:
            raise EngineError(f"{path}: line {position} kind {record.get('kind')!r}")
        size = record.get("size")
        if not (size is None or is_wire_int(size)):
            raise EngineError(f"{path}: line {position} size {size!r}")
        qualifying = record.get("qualifying")
        if not isinstance(qualifying, bool):
            raise EngineError(f"{path}: line {position} qualifying is not a boolean")
        exists = record.get("exists")
        if not isinstance(exists, bool):
            raise EngineError(f"{path}: line {position} exists is not a boolean")
        # the writer's own invariants, enforced on read: an observation has no size without a
        # file and does not qualify without a size; otherwise two `qualifying: true, size: null`
        # lines derive a stable pair (None == None) and inject a SUCCESS for a file never there
        if (size is None) != (not exists):
            raise EngineError(f"{path}: line {position}: exists {exists!r} with size {size!r}")
        if qualifying and size is None:
            raise EngineError(f"{path}: line {position}: qualifying with no size")
        # the completion state is DERIVED from the observations and the recorded count is checked
        # against it: a forged `qualifying: false, stable_polls: 2` line would otherwise inject a
        # SUCCESS from an observation that observed nothing (period-model ss3.5: the fold is a
        # pure function of the log, so a count the observations cannot produce is a log that
        # disagrees with itself)
        derived_stable = (
            (derived_stable + 1) if qualifying and size == previous_size else int(qualifying)
        )
        previous_size = size if qualifying else None
        if record.get("stable_polls") != derived_stable:
            raise EngineError(
                f"{path}: line {position} records stable_polls"
                f" {record.get('stable_polls')!r} but the observations derive"
                f" {derived_stable}"
            )
        last = record
    return WatchLog(
        run_id=run_id,
        start_at=_watch_at(path, start),
        last_at=_watch_at(path, last) if last is not None else None,
        size=last.get("size") if last is not None and pattern is None else None,
        qualifying=bool(pattern.previous)
        if pattern is not None
        else bool(last and last.get("qualifying")),
        stable_polls=max(pattern.stable.values(), default=0)
        if pattern is not None
        else derived_stable,
        watch_seq=len(records),
        pattern=pattern,
    )


def _is_json(line: bytes) -> bool:
    """Whether `line` is syntactically complete. Tornness is a SYNTAX question: a line the ss3.2
    ingress refuses for its content is a whole line, and treating it as torn would truncate it."""
    try:
        json.loads(line)
    except ValueError:
        return False
    return True


def _watch_at(path: Path, record: dict[str, Any]) -> datetime:
    # No naive_utc normalization: every "at" this reads was written by append_watch_line from
    # ctx.clock.now(), which is naive in both time domains; this is the one reader of the three
    # that never crosses the wire's aware-UTC ISO.
    at = record.get("at")
    if not isinstance(at, str):
        raise EngineError(f"{path}: a {record.get('kind')!r} line has no timestamp")
    try:
        return datetime.fromisoformat(at)
    except ValueError as exc:
        raise EngineError(f"{path}: bad observation timestamp {at!r}") from exc


def repair_tail(path: Path) -> None:
    """Make an existing JSON-lines log end on a line boundary before anything appends.

    A line is written in one call, and a crash mid-write leaves a prefix. Under the run's lock,
    with fsync: a tail that parses lost only its newline and gets one; any other tail is cut at
    the last newline, so the reader drops nothing it read before."""
    if not path.exists():
        return
    with path.open("r+b") as f:
        data = f.read()
        if not data or data.endswith(b"\n"):
            return
        cut = data.rfind(b"\n") + 1
        try:
            json.loads(data[cut:])
        except ValueError:
            f.truncate(cut)
        else:
            f.write(b"\n")
        f.flush()
        os.fsync(f.fileno())


def append_watch_line(path: Path, record: dict[str, Any]) -> None:
    """One ss3.2-canonical line, fsynced (period-model ss3.5). Append-only, so a torn tail is
    truncated on the next open instead of made atomic by rename. 0600 at creation, like every
    other spool file (DL-66)."""
    data = canonical_bytes(record) + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        write_all(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class FileObservation:
    path: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class PatternWatchProgress:
    previous: Mapping[str, FileObservation] = field(default_factory=dict)
    stable: Mapping[str, int] = field(default_factory=dict)
    polls: int = 0
    complete: bool = False


def observe_pattern(
    pattern: str, min_size: int, *, warned_names: set[str] | None = None
) -> tuple[FileObservation, ...]:
    """Observe the matches of an already validated final-component pattern."""
    result: list[FileObservation] = []
    if warned_names is None:
        warned_names = set()
    with time_watchdog(f"reading the watch pattern {pattern}"):
        for path in sorted(glob.iglob(pattern)):
            if not is_scalar_string(path):
                if path not in warned_names:
                    logging.getLogger(__name__).warning("Ignoring non-UTF-8 watch match %r", path)
                    warned_names.add(path)
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            if stat.st_size >= min_size:
                result.append(
                    FileObservation(
                        path,
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    )
                )
    return tuple(result)


def fold_pattern_poll(
    previous: PatternWatchProgress,
    observations: tuple[FileObservation, ...],
    *,
    immediate: bool,
) -> PatternWatchProgress:
    """Derive progress only from one complete durable observation."""
    current = {entry.path: entry for entry in observations}
    if len(current) != len(observations):
        raise EngineError("duplicate watcher path")
    stable = {
        name: previous.stable.get(name, 0) + 1 if previous.previous.get(name) == entry else 1
        for name, entry in current.items()
    }
    complete = (
        previous.complete
        or (immediate and previous.polls == 0 and bool(current))
        or any(count >= FW_STABLE_POLLS for count in stable.values())
    )
    return PatternWatchProgress(current, stable, previous.polls + 1, complete)


def pattern_poll_record(
    run_id: str | None, at: datetime, observations: tuple[FileObservation, ...]
) -> dict[str, Any]:
    return {
        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
        "kind": "sample",
        "run_id": run_id,
        "at": at,
        "files": [
            {
                "path": item.path,
                "device": item.device,
                "inode": item.inode,
                "size": item.size,
                "mtime_ns": item.mtime_ns,
                "ctime_ns": item.ctime_ns,
            }
            for item in observations
        ],
    }


def append_pattern_poll(
    path: Path,
    run_id: str | None,
    at: datetime,
    previous: PatternWatchProgress,
    observations: tuple[FileObservation, ...],
    *,
    immediate: bool,
    fence: Proof | None = None,
) -> PatternWatchProgress:
    """Write a sampled poll before exposing its derived progress (DL-461)."""
    result = fold_pattern_poll(previous, observations, immediate=immediate)
    if fence is not None:
        fence.check()
    append_watch_line(path, pattern_poll_record(run_id, at, observations))
    return result


def _watch_files(path: Path, record: dict[str, Any]) -> tuple[FileObservation, ...]:
    """Decode one sampled observation for the production evidence fold (DL-461)."""
    files = record.get("files")
    if not isinstance(files, list):
        raise EngineError(f"{path}: invalid sample files")
    observations: list[FileObservation] = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
            raise EngineError(f"{path}: invalid file observation")
        values = [item.get(key) for key in ("device", "inode", "size", "mtime_ns", "ctime_ns")]
        if any(not is_wire_int(value) for value in values) or any(
            cast(int, value) < 0 for value in values[:3]
        ):
            raise EngineError(f"{path}: invalid file observation")
        observations.append(FileObservation(item["path"], *(cast(int, value) for value in values)))
    return tuple(observations)


class FileWatcherAdapter:
    """ss6 FW adapter: poll every watch_interval seconds (default 60 [?] PENDING: E6) until
    watch_file exists with size >= watch_file_min_size (unset -> 0) and the size is stable
    across two consecutive qualifying polls -- `fw-existence=stable`, the default and dsl41's
    own choice (DL-258). Final-component * and ? patterns instead require an unchanged
    device, inode, size, mtime_ns and ctime_ns per pathname (DL-461). A sampled attempt keeps
    five-field stability for exact targets too (DL-467, DL-566). With no positive minimum size,
    `fw-existence=immediate` completes only when
    the run's FIRST poll, its first attempt's, finds the file -- the vendor reading (DL-566); a
    file that appears later, or a replacement attempt an update made, waits
    for stability, as under `stable`. A job with a positive minimum size always needs two
    stable observations, whatever the switch says. Completes with exit 0. Clock-driven
    (ctx.clock.sleep_until), so the same code runs in both time domains; polling is an
    idempotent read, which is why resume may re-dispatch an incomplete watch.

    Its progress is EVIDENCE, not memory (period-model ss3.5, DL-129). The first durable record
    on dispatch is a `start` line in the spool's `watch.jsonl`, then one fsynced line
    per poll, INCLUDING polls that changed nothing. Each line is appended before progress is
    updated or completion is emitted, so an audit sees every observation that moved the watch. A
    resumed watch reconstructs from the log and appends no second `start`. The spool directory
    is made, and each directory made is fsynced in its parent, before the `start` line (DL-566);
    a crash between the two leaves no `start` line, and resume dispatches the watch again under
    its bound run_id. Without a
    run_root there is no spool and the watch is memory-only (the virtual-domain harness)."""

    def __init__(
        self,
        *,
        default_interval_s: int = int(FW_DEFAULT_INTERVAL_S),
        existence: FwExistence = "stable",
    ) -> None:
        self.default_interval_s = default_interval_s  # PENDING: E6
        self.existence = existence  # DL-258: `fw-existence` from the applied runtime profile

    async def run(self, job_ir: JobIR, run_number: int, ctx: AdapterContext) -> AdapterResult:
        spec_ir = job_ir.exec_
        if not isinstance(spec_ir, FwSpec):
            raise EngineError(f"{job_ir.name!r}: FW dispatch without an FwSpec")
        interval = spec_ir.watch_interval or self.default_interval_s
        min_size = spec_ir.watch_file_min_size or 0
        # DL-258: with no minimum size, `immediate` completes when the RUN'S FIRST poll already
        # qualifies (the vendor's narrow carve-out: "the file already exists when the job
        # runs"). Once the first poll has passed without qualifying, the general rule applies
        # even under `immediate`: two stable qualifying observations, using size for exact
        # paths or five-field samples for wildcards and sampled runs (DL-461, DL-467).
        # A positive minimum always needs it. Only attempt one of a run has that first poll: a
        # replacement an update made always needs the stable observations (DL-566).
        immediate = fw_existence_immediate(job_ir, self.existence) and ctx.ordinal == 1
        pattern = PatternWatchProgress() if any(c in spec_ir.watch_file for c in "*?") else None
        sample_path = spec_ir.watch_file if pattern is not None else glob.escape(spec_ir.watch_file)
        warned_names: set[str] = set()
        first_poll_pending = True
        previous: int | None = None
        stable = 0
        run_id = ctx.run_id
        log_path: Path | None = None
        next_at = ctx.clock.now()
        if ctx.run_root is not None:
            run_dir = (
                ctx.spool
                if ctx.spool is not None
                else ctx.run_root / "runs" / f"{job_ir.name}.{run_number}"
            )
            run_dir.mkdir(parents=True, exist_ok=True)
            # the directories a watch's launch can make are known from the run root down:
            # `runs/`, the run's directory and, for a later attempt, its ordinal's. The parent of
            # each is synced at every launch, fresh or resumed, the deepest first, before the
            # log is relied on, whoever made it: a launch cut short before its syncs leaves them
            # to the next, and a sync of a synced directory changes nothing. They are addressed
            # from the engine's own run root, never by climbing from the recorded spool's name,
            # so nothing above the run root is opened. The root itself is synced for its `runs/`
            # entry, which genesis makes without a sync (DL-566)
            runs = ctx.run_root / "runs"
            run_of = runs / f"{job_ir.name}.{run_number}"
            made = [run_of / str(ctx.ordinal)] if ctx.ordinal > 1 else []
            for directory in (*made, run_of, runs):
                fsync_dir(directory.parent)
            log_path = run_dir / WATCH_LOG
            log = read_watch_log(run_dir)
            if log is None:
                repair_tail(log_path)
                if ctx.fence is not None:
                    ctx.fence.check()  # the dispatch line is an append too
                append_watch_line(
                    log_path,
                    {
                        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
                        "at": next_at,
                        "kind": "start",
                        "run_id": run_id,
                    },
                )
                fsync_dir(run_dir)  # the log's own directory entry is a record
            else:
                # RESUMED: the log's `start` line binds its evidence to the dispatched identity
                # (ss11). No second start line is appended. Its identity must match this launch
                # (DL-118). A log that appeared since preflight and names another run is a
                # stranger's; adopting it would poll a watch the journal never dispatched.
                if run_id is not None and log.run_id != run_id:
                    # exact, None included: a bound launch met a log, so the log was written
                    # under this protocol and must name the run; an idless one is foreign and
                    # adopting it would poll a watch the journal never dispatched
                    raise EngineError(
                        f"{job_ir.name}.{run_number}: watch.jsonl names run_id"
                        f" {log.run_id!r} but this run is {run_id!r} -- refusing to"
                        " adopt a stranger's watch (DL-118)"
                    )
                if pattern is None and log.pattern is not None:
                    pattern = log.pattern
                repair_tail(log_path)
                run_id = log.run_id
                if pattern is not None:
                    pattern = log.pattern or PatternWatchProgress(polls=log.watch_seq - 1)
                previous = log.size if log.qualifying else None
                stable = log.stable_polls
                next_at = log.next_poll_at(interval)
                # `watch_seq` counts the start line plus every poll line, so `== 2` is exactly one
                # poll recorded: the run's first, from which `immediate` may complete (DL-258)
                first_poll_pending = log.watch_seq == 1
                if log.complete or (immediate and log.watch_seq == 2 and log.qualifying):
                    # PR-34a, the FALLBACK reading: the PRIMARY reader is the resume ladder
                    # (`runner_startup._resume_watch`), which meets the same log earlier and
                    # INJECTS the completion without launching anything. This branch answers
                    # when a launch happened anyway (an embedder's re-dispatch, or a watch the
                    # ladder handed to the adapter) and reads completeness the same way (DL-258
                    # included), because re-polling would decide the watch against a moved world.
                    return 0
        while True:
            await ctx.clock.sleep_until(next_at)
            at = ctx.clock.now()
            if pattern is not None:
                observations = observe_pattern(sample_path, min_size, warned_names=warned_names)
                if log_path is None:
                    pattern = fold_pattern_poll(pattern, observations, immediate=immediate)
                else:
                    pattern = append_pattern_poll(
                        log_path,
                        run_id,
                        at,
                        pattern,
                        observations,
                        immediate=immediate,
                        fence=ctx.fence,
                    )
                if pattern.complete:
                    return 0
                next_at = at + timedelta(seconds=interval)
                continue
            try:
                with time_watchdog(f"reading {spec_ir.watch_file}"):
                    size: int | None = os.stat(spec_ir.watch_file).st_size
            except OSError:
                size = None
            qualifying = size is not None and size >= min_size
            stable = (stable + 1) if qualifying and size == previous else int(qualifying)
            if log_path is not None:
                # observe -> RE-CHECK THE FENCE -> append -> move progress. Write-ahead per poll:
                # an observation that changed the watch before it was durable is one audit cannot
                # see, and a line appended after leadership was lost is evidence written by a
                # non-leader (period-model ss3.5, PR-03).
                if ctx.fence is not None:
                    ctx.fence.check()
                append_watch_line(
                    log_path,
                    {
                        "artifact_format_version": ARTIFACT_FORMAT_VERSION,
                        "at": at,
                        "exists": size is not None,
                        "kind": "poll",
                        "qualifying": qualifying,
                        "run_id": run_id,
                        "size": size,
                        "stable_polls": stable,
                    },
                )
            previous = size if qualifying else None
            if stable >= FW_STABLE_POLLS or (immediate and first_poll_pending and qualifying):
                return 0
            first_poll_pending = False
            next_at = at + timedelta(seconds=interval)
