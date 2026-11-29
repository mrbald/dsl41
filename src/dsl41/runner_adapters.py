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
and stops the command with `stop_ladder` (spec-wiring 2b, DL-426).
"""

from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import logging
import os
import resource
import shlex
import signal
import stat
import subprocess
import sys
import time
import uuid

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from dsl41.runner_environment import inherited_environment, resolve_streams
from typing import Any, Final, Protocol, cast, get_args, runtime_checkable


from dsl41 import runner_procid as _procid
from dsl41 import runner_wrapper as _wrapper
from dsl41.runner_wrapper import WrapperOutcome
from dsl41.runtime_policy import LIMIT_RESOURCES, StreamMode, job_limits, stream_target
from dsl41.canon import (
    ARTIFACT_FORMAT_VERSION,
    CanonError,
    canonical_bytes,
    decode,
    is_scalar_json,
    is_scalar_string,
    is_wire_int,
)
from dsl41.ir import ExecSpec, FwSpec, JobIR
from dsl41.runner_procid import SPEC_VERSION, fsync_dir, spool_version_supported, write_all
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


class AttemptObserver(Protocol):
    """What an observed adapter reports about one attempt while its wrapper runs: the attempt
    tier's observations (spec-wiring 2b). Each call returns at once."""

    def spawn_recorded(self, spawn: Mapping[str, Any]) -> None: ...

    def status_recorded(self, status: Mapping[str, Any]) -> None: ...

    def spawn_failed(self, error: str) -> None: ...

    def wrapper_exited(self, spawn: Mapping[str, Any] | None) -> None: ...


@dataclass
class Launch:
    """One observed attempt's wrapper, as the adapter holds it: what `abort` needs to stop a
    wrapper that has not recorded a launch (DL-359), and the observer its reports go to."""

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
    wait_for_spawn: bool = False
    #: True once `abort` killed a wrapper that had launched nothing
    killed: bool = False

    @property
    def spec_sent(self) -> bool:
        """Whether the whole spec line reached the kernel: written, and no byte of it left in
        the transport's buffer. Until then the wrapper cannot hold the line's newline, its last
        byte, so it has launched nothing (DL-359, DL-575). A lifeline this process closed was
        closed after the line was delivered; a killed wrapper got no line."""
        if not self.spec_written or self.killed:
            return False
        return self.lifeline is None or self.lifeline.transport.get_write_buffer_size() == 0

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

    def abort(self) -> bool:
        """Stop the wrapper before the tier has seen `spawn.json` (the tier's `kill_wrapper`).
        Until the whole spec line reached the kernel `release` kills the wrapper, which has
        launched nothing (DL-359, DL-575). After it, a `spawn.json` already written names the
        command, and the adapter's next poll posts it, so the tier's ladder stops it. A
        selected KILLJOB keeps the lifeline until spawn observation starts its ladder (DL-462).
        Otherwise `release` closes the lifeline: the wrapper starts no command, or ends what it
        launched, and records it, as at engine death. True means that launch is still pending.
        A wrapper not yet spawned is stopped by the adapter as soon as it exists."""
        self.aborted = True
        if self.proc is None:
            return False
        if self.spec_sent:
            if self.wait_for_spawn:
                return self.proc.returncode is None
            if self.spool is not None and (self.spool / "spawn.json").exists():
                return False
        self.release()
        return False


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


def load_json(path: Path) -> dict[str, Any] | None:
    """Tolerant spool read: missing or unparseable -> None (an unreadable record is never trusted
    for signaling; the ladder falls through).

    A record carrying an unpaired surrogate is unreadable (PR-10a): it decodes, but nothing
    downstream can canonicalize it. So are bytes that are not UTF-8 (DL-151); they are decoded as
    strict UTF-8 before parsing, because `json.load` on a binary handle accepts UTF-16 and UTF-32
    (DL-229).

    A `version` this binary does not implement is unreadable too: the `Wrapper-owned spool files`
    row of docs/protocol-evolution.md is tolerant on fields and STRICT on versions. None is this
    reader's whole refusal vocabulary, and every caller's next step is safe: an unread
    `status.json` becomes `exit_status_unobservable`, never a success, and an unread `spawn.json`
    is a group this engine will not signal."""
    try:
        with path.open("rb") as f:
            loaded = json.loads(f.read().decode("utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(loaded, dict) or not is_scalar_json(loaded):
        return None
    if not spool_version_supported(loaded):
        return None
    return loaded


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
    """Build the live CMD wrapper input (ss6a, DL-492, DL-575)."""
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
            spec_ir.command,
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
    through aliases; their exports reach every command part (DL-492). The selected shell
    runs it with -c; the child applies job limits before exec.
    PENDING: E5 vendor parity for profile failure.

    The attempt tier stops the command (`stop_ladder`, `Launch.abort`). `Launch.release` decides
    for every way out of a launch: before the whole spec line reached the kernel it SIGKILLs the
    wrapper, which has launched nothing, and after it it closes the pipe. The wrapper's stdin is its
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
        wrapper that exited with no record. The tier stops the command itself (`stop_ladder`)
        and decides the outcome; this method only observes. Every spool record must name this
        attempt's run id (DL-118).

        Cancelled, the engine is leaving: `Launch.release` kills a wrapper that has not got
        its whole spec line, which is reaped at once, or closes the lifeline, so the wrapper
        ends its command and records it as at engine death, and the wait for that is bounded."""
        run_dir, spec = _build_run_spec(job_ir, run_number, ctx, grace_seconds=self.grace_seconds)
        if not launch.aborted:
            try:
                _prepare_output_files(job_ir, spec, ctx.std_file_mode)
            except OSError as exc:
                launch.observer.spawn_failed(f"output preparation failed: {exc}")
                return
        run_id = str(spec["run_id"])
        try:
            # the wrapper carries the attempt's cookie too; every reading of what is left leaves
            # it out by the pid `spawn.json` names (docs/wrapper-protocol.md)
            cookie = ctx.env.get(_procid.COOKIE_ENV)
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(_WRAPPER_PATH),
                    stdin=asyncio.subprocess.PIPE,
                    env={
                        **inherited_environment(
                            os.environ if ctx.startup_env is None else ctx.startup_env
                        ),
                        **({} if cookie is None else {_procid.COOKIE_ENV: cookie}),
                    },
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
            await self._watch(run_dir, run_id, proc, launch)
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
        self, run_dir: Path, run_id: str, proc: asyncio.subprocess.Process, launch: Launch
    ) -> None:
        """Poll for `spawn.json` while the wrapper runs, then read its record."""
        exited = asyncio.ensure_future(proc.wait())
        spawn: dict[str, Any] | None = None
        while spawn is None and not exited.done():
            spawn = spool_record(run_dir / "spawn.json", run_id)
            if spawn is not None:
                launch.observer.spawn_recorded(spawn)
            else:
                await asyncio.wait({exited}, timeout=SPOOL_POLL_S)
        await asyncio.wait({exited})
        if spawn is None:
            spawn = spool_record(run_dir / "spawn.json", run_id)
            if spawn is not None:
                launch.observer.spawn_recorded(spawn)  # before the record, as the chart needs
        status = spool_record(run_dir / "status.json", run_id)
        if status is not None:
            launch.observer.status_recorded(status)
        else:
            launch.observer.wrapper_exited(spawn)


#: how often an observed attempt's spool is read for `spawn.json` while its wrapper runs
SPOOL_POLL_S: Final = 0.05
#: what a leaving engine waits for a wrapper beyond its grace, once the lifeline is closed
SPOOL_EXIT_MARGIN_S: Final = 5.0


def spool_record(path: Path, run_id: str) -> dict[str, Any] | None:
    """One spool record of an observed attempt, or None while it is absent or unreadable. A
    record that names another run id is a stranger's and refuses (DL-118)."""
    doc = load_json(path)
    if doc is not None and not spool_names_run(doc, run_id=run_id):
        raise EngineError(
            f"{path.parent}: {path.name} reports run_id {doc.get('run_id')!r} but this attempt"
            f" is {run_id!r} -- refusing to act on a stranger's record (DL-118)"
        )
    return doc


def group_exists(pgid: int) -> bool:
    """Whether a process group with this id still has a member this engine may signal."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def group_has_live_member(pgid: int) -> bool:
    """Whether the process group has a member that is not a zombie: a member that outlived a
    stop, as opposed to a dead leader its parent has not reaped yet. Linux reads /proc
    (`runner_procid.linux_group_has_live_member`); elsewhere `ps` lists the groups. A listing
    that fails proves nothing gone, so it reads as a live member (DL-426)."""
    if sys.platform.startswith("linux"):
        return _procid.linux_group_has_live_member(pgid)
    listing = subprocess.run(
        ["ps", "-A", "-o", "pgid=,stat="],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    )
    if listing.returncode != 0:
        return True
    for line in listing.stdout.splitlines():
        group, _, state = line.strip().partition(" ")
        if group == str(pgid) and not state.strip().startswith("Z"):
            return True
    return False


async def stop_ladder(
    pgid: int,
    start_token: str,
    grace_term_s: float,
    members: Callable[[], Mapping[int, str] | _procid.Left] | None = None,
    *,
    term: bool = True,
    pidfd: bool | None = None,
) -> None:
    """The stop ladder on a command (spec-drain): TERM, wait up to `grace_term_s`, then KILL.
    The ladder ends at its KILL. `term` False starts the cookie's ladder at the wait: a
    restart's first reading, which reads the cookie, sent the TERM already (spec-restart §3).

    `members`, where the process cookie can be read, is one reading of everything left of the
    attempt, by pid with each one's start token (`runner_stops.EngineStops.left`). Each step
    reads it afresh and signals every pid once, by itself, after its start token is checked:
    through a pidfd where supported, else os.kill (`runner_procid.signal_ours`, DL-436);
    no group signal is sent. A process that
    moves between groups gets one TERM and one KILL; one forked after a reading gets the next
    step's. The wait ends early once every process the TERM reached is gone.

    Without `members` the ladder runs on the group: TERM goes only to a group whose leader is
    still the recorded process (the pid-reuse guard). The KILL goes while the leader lives,
    and also once it is gone while the group still exists, since a member that ignores TERM
    must not outlive the stop (DL-226; under dash `sh` leads the group and its children can
    outlive it). A group that vanished gets nothing; a new leader taking that exact id inside
    the window is the ladder's stated hazard."""
    if members is not None:

        def reading() -> _procid.Left:
            assert members is not None
            found = members()
            return found if isinstance(found, _procid.Left) else _procid.Left("ours", found)

        termed = dict(reading().pids)
        for pid, start in termed.items() if term else ():
            _procid.signal_ours(pid, start, signal.SIGTERM, pidfd=pidfd)
        deadline = time.monotonic() + grace_term_s
        while time.monotonic() < deadline and any(
            _procid.verify_alive(pid, start) for pid, start in termed.items()
        ):
            await asyncio.sleep(SPOOL_POLL_S)
        kill_reading = reading()
        failures = []
        for pid, start in kill_reading.pids.items():
            if not _procid.signal_ours(pid, start, signal.SIGKILL, pidfd=pidfd):
                try:
                    gone = _procid.scanned_process_gone(pid, start)
                except OSError as exc:
                    failures.append(f"identity read failed: {exc}")
                else:
                    if not gone:
                        failures.append(f"KILL not sent to pid {pid}")
        if kill_reading.kind == "unknown":
            failures.append(kill_reading.reason)
        if failures:
            raise OSError(f"KILL not confirmed: {'; '.join(failures)}")
        return
    if not _procid.verify_alive(pgid, start_token):
        return
    _procid.killpg_quiet(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_term_s
    while time.monotonic() < deadline and _procid.verify_alive(pgid, start_token):
        await asyncio.sleep(SPOOL_POLL_S)
    if _procid.verify_alive(pgid, start_token) or group_exists(pgid):
        _procid.killpg_quiet(pgid, signal.SIGKILL)


async def selected_signal_ladder(
    pgid: int,
    start_token: str,
    signals: tuple[int, ...],
    members: Callable[[], _procid.Left] | None = None,
    *,
    pidfd: bool | None = None,
) -> None:
    """Use fresh cookie proofs at each step, or the initially proved group's continuity.
    Retain signal failures, as the ordinary stop ladder does (DL-462)."""
    # RuntimePolicySettings validates every selected ladder as nonempty (DL-462).
    assert signals
    group_proved = members is None and _procid.verify_alive(pgid, start_token)
    if members is None and not group_proved:
        return

    def reading() -> _procid.Left:
        if members is not None:
            return members()
        if group_proved and group_has_live_member(pgid):
            return _procid.Left("ours")
        return _procid.NOTHING_LEFT

    failures: list[str] = []

    def remember(message: str) -> None:
        if message not in failures:
            failures.append(message)

    def finish() -> None:
        if failures:
            raise OSError("; ".join(failures))

    for index, sig in enumerate(signals):  # pragma: no branch -- nonempty; last returns
        found = reading()
        if found.kind == "none":
            finish()
            return
        if found.kind == "unknown":
            remember(found.reason or "target reading unknown")
        if members is None:
            _procid.killpg_quiet(pgid, sig)
        else:
            for pid, token in found.pids.items():
                if not _procid.signal_ours(pid, token, sig, pidfd=pidfd):
                    try:
                        gone = _procid.scanned_process_gone(pid, token)
                    except OSError as exc:
                        remember(f"identity read failed: {exc}")
                    else:
                        if not gone:
                            remember(f"signal {sig} not sent to pid {pid}")
        if index == len(signals) - 1:
            finish()
            return
        deadline = time.monotonic() + 5.0
        while True:
            left = reading()
            if left.kind == "none":
                finish()
                return
            if left.kind == "unknown":
                remember(left.reason or "target reading unknown")
            delay = deadline - time.monotonic()
            if delay <= 0:
                break
            await asyncio.sleep(min(SPOOL_POLL_S, delay))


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


def spool_names_run(
    doc: Mapping[str, Any] | None,
    *,
    job: str | None = None,
    run_number: int | None = None,
    run_id: str | None = None,
) -> bool:
    """DL-118's identity gate, one owner (DL-178y): does this spool document (`spawn.json`,
    `status.json`, `watch.jsonl`'s start line, anything dict-shaped) name this run? False on an
    absent document or a `job`, `run_number` or `run_id` mismatch, each checked only when the
    caller supplies it. Callers keep their own posture on a False: raise loudly (a live path,
    corruption or spoof) or degrade silently (offline reporting); this predicate answers only
    "does it name the run".

    `job`, `run_number` and `run_id` are keyword-only: a positional `spool_names_run(doc, run_id)`
    would bind to `job`, the identity-check mistake this function exists to prevent."""
    if doc is None:
        return False
    if job is not None and doc.get("job") != job:
        return False
    if run_number is not None and doc.get("run_number") != run_number:
        return False
    if run_id is not None and doc.get("run_id") != run_id:
        return False
    return True
