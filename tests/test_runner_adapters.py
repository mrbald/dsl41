"""Clock, real-adapter, and result-mapping tests (phase 11b).

Normative spec: docs/runner-design.md ss6 (adapters), ss6a (the wrapper
tier), ss9 (time domains), and runner_clock.py's / runner_adapters.py's own
docstrings for RealClock, LocalCommandAdapter, FileWatcherAdapter, and the
Terminated/Failed/AdapterResult contract. The wrapper crash matrix, kill-boundary tests, and
crash-recovery integration test are tests/test_runner_lifecycle.py's
territory (owned elsewhere, not duplicated here) -- this file stays on the
adapters and clocks themselves: does RealClock behave per ss9, does a real
command run end to end through the wrapper with the documented log/stdin/
profile semantics, does FileWatcherAdapter's polling state machine match ss6
under a deterministic VirtualClock, and does the engine map every
AdapterResult shape (including a contract violation) the way Engine.
_run_adapter's code says it does.

House style follows test_runner.py: one asyncio.run per async scenario,
tmp_path for real-domain run roots. Every expected outcome here was verified
empirically against the real runner/wrapper before the assertion was written
(CLAUDE.md: fidelity is tested, not asserted) -- see the final report for
anything that surprised us or contradicted the design doc.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from subprocess_harness import wait_for

from dsl41 import runner_adapters, runner_procid as _procid
from dsl41.ir import JobIR, lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import (
    AdapterContext,
    AdapterResult,
    Failed,
    FileWatcherAdapter,
    Launch,
    LocalCommandAdapter,
    Terminated,
    spool_names_run,
)
from dsl41.runner_clock import EngineError, RealClock, VirtualClock
from dsl41.runner_journal import read_records
from dsl41.runner_startup import start_run
from dsl41.runner_wrapper import PAUSE_ENV

if not sys.platform.startswith(("linux", "darwin")):  # pragma: no cover
    pytest.skip("the adapters/wrapper tier is POSIX-only", allow_module_level=True)

T0 = datetime(2026, 7, 1, 8, 0)


# ---------------------------------- 1a. one result, one reported status (C7)


class _ReturnsAdapter:
    """An adapter that hands back exactly what the test names."""

    def __init__(self, result: object) -> None:
        self.result = result

    async def run(self, job_ir: JobIR, run_number: int, ctx: AdapterContext) -> Any:
        return self.result


def _live_status(text: str, result: object) -> dict:
    """What the LIVE path puts on the STATUS input for `result`."""
    engine = Engine(
        lower_source(text), clock=VirtualClock(start=T0), adapters={"CMD": _ReturnsAdapter(result)}
    )
    seen: list[Event] = []
    engine._enqueue = lambda ev, **_kw: seen.append(ev)  # type: ignore[method-assign]
    asyncio.run(engine._run_adapter(engine.oracle.catalog.jobs["j"], 1, _ReturnsAdapter(result)))
    [event] = seen
    assert {event.payload["job"], event.payload["run_number"]} == {"j", 1}
    return {k: v for k, v in event.payload.items() if k not in ("job", "run_number")}


def _resumed_status(run_root: Path, text: str, status: dict) -> dict:
    """What the restart's observation feeds for the same record: the open attempt goes through the
    attempt chart with `status` as its `status.json`, and its plan's feed step carries the
    STATUS fields the record maps to."""
    import json

    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_journal import read_records
    from dsl41.runner_startup import resume_run

    engine = start_run(
        lower_source(text),
        run_root,
        clock=VirtualClock(start=T0),
        adapters={"CMD": FakeAdapter(default=None)},  # parks the run: open at the restart
    )

    async def scenario() -> None:
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        [dispatch] = [r.payload for _, r in read_records(run_root) if r.kind == "dispatch"]
        spool = Path(dispatch["spool"])
        spool.mkdir(parents=True)
        identity = {"version": 1, "run_id": dispatch["attempt"], "job": "j", "run_number": 1}
        (spool / "status.json").write_text(json.dumps({**identity, **status}))
        resumed = await resume_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await resumed.run_until_quiescent(T0)  # the catch-up observes it (spec-restart §4)
        await resumed.shutdown()
        assert resumed.journal is not None
        resumed.journal.close()

    asyncio.run(scenario())
    [plan] = [
        r.payload
        for _, r in read_records(run_root)
        if r.kind == "follow_up" and r.payload["event"] == "plan"
    ]
    [step] = plan["steps"]
    return {k: v for k, v in step["payload"].items() if k not in ("job", "run_number")}


def test_one_adapter_result_is_reported_the_same_live_and_at_resume(tmp_path: Path) -> None:
    """DL-145. Turning an `AdapterResult` into the STATUS input's payload
    had two bodies, and they did not agree.

    Both spelled the exit code, TERMINATED and FAILURE the same way. The
    FOURTH case is where they parted: the engine REFUSED a result it could
    not classify, and the resume ladder's copy fell through to FAILURE --
    fabricating a fate for a run nobody read, on the one path where a run's
    fate is being recovered rather than observed.

    One body now (`runner_adapters.status_payload`), driven here through the
    live call site and the restart's attempt chart over the same records. The
    restart reads a wrapper record only through `outcome_from_status`, so an
    unclassifiable result has no door there any more."""
    from dsl41.runner_adapters import outcome_from_status, status_payload

    text = "insert_job: j\njob_type: c\ncommand: x\nmachine: m1\n"
    records = (
        {"outcome": "exited", "exit_code": 0},
        {"outcome": "exited", "exit_code": 7},
        {"outcome": "signaled", "signal": 9},
        {"outcome": "terminated", "cause": "wrapper lost"},
        {"outcome": "spawn_failed", "error": "EMFILE"},
    )
    for index, record in enumerate(records):
        result = outcome_from_status(record)
        if record["outcome"] == "spawn_failed":
            result = Failed("wrapper_spawn_failed")  # the attempt's spawn_failed mapping
        expected = status_payload(result, where="pin")
        live = _live_status(text, result)
        resumed = _resumed_status(tmp_path / f"root{index}", text, record)
        assert live == expected == resumed, record

    # and the fourth case refuses, naming the run it could not report on
    with pytest.raises(EngineError, match="adapter for 'j' returned"):
        _live_status(text, "not an adapter result")


# --------------------------------------------------------------- 1. RealClock


def test_real_clock_now_is_naive_utc_close_to_the_system_clock() -> None:
    """(runner-design ss9 / RealClock docstring): now() is NAIVE UTC (tzinfo
    stripped) so DST never runs the oracle's non-decreasing feed discipline
    backwards -- and it tracks the wall clock, not some fixed epoch."""
    clock = RealClock()
    now = clock.now()
    assert now.tzinfo is None
    reference = datetime.now(UTC).replace(tzinfo=None)
    assert abs((reference - now).total_seconds()) < 2.0


def test_real_clock_wait_until_returns_early_when_interrupted() -> None:
    """(RealClock docstring): wait_until sleeps in bounded slices toward `t`
    but wakes immediately when `interrupt` fires from another task -- the
    mechanism that lets queue activity re-plan the real-domain loop's wait
    without polling."""

    async def scenario() -> float:
        clock = RealClock()
        interrupt = asyncio.Event()

        async def fire() -> None:
            await asyncio.sleep(0.05)
            interrupt.set()

        setter = asyncio.create_task(fire())
        start = time.monotonic()
        await clock.wait_until(clock.now() + timedelta(seconds=10), interrupt=interrupt)
        elapsed = time.monotonic() - start
        await setter
        return elapsed

    elapsed = asyncio.run(scenario())
    assert elapsed < 1.0  # nowhere near the 10s deadline it was given


def test_real_clock_sleep_until_sleeps_roughly_the_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(RealClock docstring): sleep_until is a plain sleep for the requested
    delta -- and a deadline already in the past returns immediately rather
    than blocking.

    The clock's `now` is held at one instant and the sleeps it asks for are
    recorded, so neither check depends on how long a loaded box takes
    between two reads of the clock or to wake the task: one sleep of exactly
    the delta for the future deadline, none for the past one."""
    real_sleep = asyncio.sleep
    asked: list[float] = []

    async def recording_sleep(seconds: float) -> None:
        asked.append(seconds)
        await real_sleep(seconds)

    class HeldClock(RealClock):
        instant = RealClock().now()

        def now(self) -> datetime:
            return self.instant

    async def scenario() -> tuple[float, list[float]]:
        clock = HeldClock()
        t0 = time.monotonic()
        await clock.sleep_until(clock.now() + timedelta(seconds=0.2))
        forward = time.monotonic() - t0
        future = list(asked)
        await clock.sleep_until(clock.now() - timedelta(seconds=5))
        return forward, future

    monkeypatch.setattr(asyncio, "sleep", recording_sleep)
    forward, future = asyncio.run(scenario())
    assert future == [0.2]
    assert forward >= 0.15  # a real sleep happened
    assert asked == future  # the past deadline asked for no sleep


# --------------------------------------------- 2. end-to-end real domain (CMD)


async def _run_real(
    text: str, run_root: Path, jobs: list[str], *, grace_seconds: float = 2.0
) -> Engine:
    """start_run + inject STARTJOB for every job at `now`, run to
    quiescence, shut down, close the journal -- the shared shape of every
    LocalCommandAdapter end-to-end scenario below. shutdown() matters here,
    not just for cleanliness: the real-domain quiescence check does not wait
    for an in-flight cancellation teardown (ss4/DL-43 item 5 -- "settling is
    undecidable and unnecessary" in the real domain), so status.json is only
    guaranteed written once shutdown()'s gather has returned."""
    catalog = lower_source(text)
    clock = RealClock()
    engine = start_run(
        catalog,
        run_root,
        clock=clock,
        adapters={"CMD": LocalCommandAdapter(grace_seconds=grace_seconds)},
    )
    now = clock.now()
    for job in jobs:
        engine.inject(Event(at=now, kind="STARTJOB", payload={"job": job}))
    await engine.run_until_quiescent(datetime.max)
    await engine.shutdown()
    assert engine.journal is not None
    engine.journal.close()
    return engine


def test_exit_zero_is_success_exit_three_is_failure(tmp_path: Path) -> None:
    """(runner-design ss4 DL-33 boundary, through the real adapter): the
    wrapper reports the raw exit code only; SEM-09's default boundary
    (max_exit_success=0) stays the oracle's call, never the adapter's."""
    text = (
        "insert_job: exit0\njob_type: c\ncommand: exit 0\nmachine: m1\n\n"
        "insert_job: exit3\njob_type: c\ncommand: exit 3\nmachine: m1\n"
    )
    engine = asyncio.run(_run_real(text, tmp_path / "run", ["exit0", "exit3"]))
    assert engine.oracle.store.job["exit0"].status == "SUCCESS"
    assert engine.oracle.store.job["exit0"].exit_code == 0
    assert engine.oracle.store.job["exit3"].status == "FAILURE"
    assert engine.oracle.store.job["exit3"].exit_code == 3


def test_max_exit_success_threshold_honored_oracle_side(tmp_path: Path) -> None:
    """(runner-design ss4 DL-33 boundary): max_exit_success: 2 makes exit
    code 2 a SUCCESS through the real adapter -- the same boundary function
    the oracle applies to a scripted FakeAdapter run."""
    text = "insert_job: mx\njob_type: c\ncommand: exit 2\nmachine: m1\nmax_exit_success: 2\n"
    engine = asyncio.run(_run_real(text, tmp_path / "run", ["mx"]))
    assert engine.oracle.store.job["mx"].status == "SUCCESS"
    assert engine.oracle.store.job["mx"].exit_code == 2


@pytest.mark.parametrize("prefixes", [("", ""), (">", ">"), (">>", ">>"), (">", ">>"), (">>", ">")])
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_std_out_file_append_semantics(tmp_path, prefixes, shared, exists):
    """DL-460: source operators select each stream's preparation before a real launch."""
    out, err = tmp_path / "custom.out", tmp_path / ("custom.out" if shared else "custom.err")
    if exists:
        for path in {out, err}:
            path.write_text("PRESEED\n")
            path.chmod(0o640)
    text = (
        "insert_job: apj\njob_type: c\ncommand: echo stdout; echo stderr >&2\n"
        f"std_out_file: {prefixes[0]}{out}\nstd_err_file: {prefixes[1]}{err}\n"
    )
    engine = asyncio.run(_run_real(text, tmp_path / "run", ["apj"]))
    assert engine.oracle.store.job["apj"].status == "SUCCESS"
    for path, prefix, output in ((out, prefixes[0], "stdout\n"), (err, prefixes[1], "stderr\n")):
        truncated = ">" in prefixes if shared else prefix == ">"
        assert path.read_text() == ("PRESEED\n" if exists and not truncated else "") + (
            "stdout\nstderr\n" if shared else output
        )
        assert path.stat().st_mode & 0o777 == (0o640 if exists else 0o600)


def test_truncation_precedes_wrapper_launch(tmp_path, monkeypatch):
    out, root = tmp_path / "out", tmp_path / "run"
    out.write_text("old\n")
    specs = []
    build, spawn = runner_adapters._build_run_spec, asyncio.create_subprocess_exec

    def capture(*args, **kwargs):
        directory, spec = build(*args, **kwargs)
        specs.append(spec)
        return directory, spec

    async def checked_spawn(*args, **kwargs):
        [dispatch] = [
            record.payload for _, record in read_records(root) if record.kind == "dispatch"
        ]
        assert dispatch["paths"]["std_out_file"] == str(out)
        assert out.read_bytes() == b""
        assert set(specs[0]) == {
            "version",
            "run_id",
            "job",
            "run_number",
            "command",
            "shell",
            "run_dir",
            "stdout_path",
            "stderr_path",
            "stdin_path",
            "grace_seconds",
            "env",
        }
        assert specs[0]["version"] == _procid.SPEC_VERSION
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(runner_adapters, "_build_run_spec", capture)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", checked_spawn)
    asyncio.run(
        _run_real(
            f"insert_job: j\njob_type: c\ncommand: echo new\nstd_out_file: >{out}\n", root, ["j"]
        )
    )
    assert len(specs) == 1 and out.read_text() == "new\n"


@pytest.mark.parametrize("kind,expected", [("null", "SUCCESS"), ("directory", "FAILURE")])
def test_nonregular_output_prefix_preserves_wrapper_behavior(tmp_path, kind, expected):
    target = Path(os.devnull) if kind == "null" else tmp_path
    results = []
    for prefix, name in (("", "plain"), (">", "truncate")):
        root = tmp_path / name
        text = f"insert_job: j\njob_type: c\ncommand: echo output\nstd_out_file: {prefix}{target}\n"
        engine = asyncio.run(_run_real(text, root, ["j"]))
        status = json.loads((root / "runs" / "j.1" / "1" / "status.json").read_text())
        results.append(
            (
                engine.oracle.store.job["j"].status,
                status["outcome"],
                status.get("exit_code"),
                status.get("error"),
            )
        )
    assert results[0] == results[1]
    assert results[1][0] == expected


def test_truncate_failure_prevents_launch(tmp_path, monkeypatch):
    out, witness, root = tmp_path / "out", tmp_path / "witness", tmp_path / "run"
    opened = os.open
    truncated = os.ftruncate
    descriptors = []

    def capture_open(path, *args, **kwargs):
        fd = opened(path, *args, **kwargs)
        if path == str(out):
            descriptors.append(fd)
        return fd

    def fail_truncate(fd, length):
        if fd in descriptors:
            raise OSError(errno.EIO, "synthetic output I/O failure")
        return truncated(fd, length)

    async def unexpected_spawn(*args, **kwargs):
        pytest.fail("output preparation failure launched a wrapper")

    monkeypatch.setattr(os, "open", capture_open)
    monkeypatch.setattr(os, "ftruncate", fail_truncate)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_spawn)
    text = f"insert_job: j\njob_type: c\ncommand: touch {witness}\nstd_out_file: >{out}\n"
    engine = asyncio.run(_run_real(text, root, ["j"]))
    assert engine.oracle.store.job["j"].status == "FAILURE" and not witness.exists()
    [outcome] = [record.payload for _, record in read_records(root) if record.kind == "outcome"]
    assert outcome["outcome"] == "spawn_failed"
    assert "output preparation failed" in outcome["status"]["error"]
    for fd in descriptors:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)


@pytest.mark.parametrize("source", [">name", "./>name", "absolute", "$TARGET"])
def test_literal_leading_greater_than_filename(tmp_path, monkeypatch, source):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TARGET", ">name")
    literal, plain = tmp_path / ">name", tmp_path / "name"
    literal.write_text("literal\n")
    plain.write_text("plain\n")
    text = f"insert_job: j\njob_type: c\ncommand: echo new\nstd_out_file: {literal if source == 'absolute' else source}\n"
    asyncio.run(_run_real(text, tmp_path / "run", ["j"]))
    assert literal.read_text() == "literal\n" + ("" if source == ">name" else "new\n")
    assert plain.read_text() == ("new\n" if source == ">name" else "plain\n")


def test_default_log_naming_under_run_root_logs(tmp_path: Path) -> None:
    """(runner-design ss6): with no std_out_file/std_err_file, output goes to
    <run_root>/logs/<job>.<run_number>.{out,err}."""
    text = "insert_job: dlj\njob_type: c\ncommand: echo out_text; echo err_text 1>&2\nmachine: m1\n"
    run_root = tmp_path / "run"
    engine = asyncio.run(_run_real(text, run_root, ["dlj"]))
    assert engine.oracle.store.job["dlj"].status == "SUCCESS"
    assert (run_root / "logs" / "dlj.1.out").read_text() == "out_text\n"
    assert (run_root / "logs" / "dlj.1.err").read_text() == "err_text\n"


def test_std_in_file_feeds_the_command_stdin(tmp_path: Path) -> None:
    """(runner-design ss6, LocalCommandAdapter docstring): std_in_file feeds
    the command's stdin (else /dev/null) -- `cat` echoes it straight to the
    default stdout log."""
    infile = tmp_path / "input.txt"
    infile.write_text("fed-via-stdin\n")
    text = f"insert_job: catj\njob_type: c\ncommand: cat\nmachine: m1\nstd_in_file: {infile}\n"
    run_root = tmp_path / "run"
    engine = asyncio.run(_run_real(text, run_root, ["catj"]))
    assert engine.oracle.store.job["catj"].status == "SUCCESS"
    assert (run_root / "logs" / "catj.1.out").read_text() == "fed-via-stdin\n"


def test_profile_sourced_before_the_command(tmp_path: Path) -> None:
    """(runner-design ss6, DL-492): `profile` sources before the command.
    A variable it exports is visible to the command."""
    profile = tmp_path / "profile.sh"
    profile.write_text("export MYVAR=hello\n")
    text = f"insert_job: prj\njob_type: c\ncommand: echo $MYVAR\nmachine: m1\nprofile: {profile}\n"
    run_root = tmp_path / "run"
    engine = asyncio.run(_run_real(text, run_root, ["prj"]))
    assert engine.oracle.store.job["prj"].status == "SUCCESS"
    assert (run_root / "logs" / "prj.1.out").read_text() == "hello\n"


def test_failing_profile_fails_the_job_with_shs_exit_code(tmp_path: Path) -> None:
    """(runner-design ss6/ss15 E5, PENDING): a profile that cannot be sourced
    fails the job with sh's OWN exit code for the failed `.` builtin, never a
    guessed/synthesized code. That code is platform-sh-specific (bash 3.2 in
    POSIX mode on macOS says 1; dash on Debian/Ubuntu says 2), so the
    expectation is derived from /bin/sh itself with the exact construct the
    adapter composes -- the pin is "whatever sh says", not a number."""

    missing = tmp_path / "does-not-exist.sh"
    profile = tmp_path / "failing-profile.sh"
    profile.write_text(f". {missing}\n")
    text = (
        "insert_job: bpj\njob_type: c\ncommand: echo should-not-run\n"
        f"machine: m1\nprofile: {profile}\n"
    )
    expected = subprocess.run(
        ["/bin/sh", "-c", f". {profile} && echo should-not-run"],
        capture_output=True,
        check=False,
    ).returncode
    assert expected != 0  # the readable profile fails while sourcing its missing dependency
    run_root = tmp_path / "run"
    engine = asyncio.run(_run_real(text, run_root, ["bpj"]))
    assert engine.oracle.store.job["bpj"].status == "FAILURE"
    assert engine.oracle.store.job["bpj"].exit_code == expected  # PENDING: E5
    assert (run_root / "logs" / "bpj.1.out").read_text() == ""


def test_killjob_mid_run_terminates_and_no_completion_overwrites_it(tmp_path: Path) -> None:
    """(runner-design ss4 "the oracle decides, the shell kills"): KILLJOB
    after the wrapper has spawned the command terminates the real process;
    the store lands TERMINATED and status.json records the signal. No
    natural-exit report arrives to overwrite it: a cancelled adapter's run()
    re-raises CancelledError instead of reaching the completion enqueue
    (runner.py module docstring), so drops stays empty.

    The kill waits for spawn.json, not for a fixed offset. A KILLJOB stamped
    a fixed beat after STARTJOB is admitted at once when the loop stalls
    that long before the adapter task first runs; the cancel then lands on
    a task that never spawned a wrapper, and no status.json is written. The
    sleep is long so the kill always precedes the natural exit."""
    text = "insert_job: kj\njob_type: c\ncommand: sleep 30\nmachine: m1\n"
    run_root = tmp_path / "run"
    spawned = run_root / "runs" / "kj.1" / "1" / "spawn.json"

    async def scenario() -> Engine:
        catalog = lower_source(text)
        clock = RealClock()
        engine = start_run(
            catalog, run_root, clock=clock, adapters={"CMD": LocalCommandAdapter(grace_seconds=2.0)}
        )
        engine.inject(Event(at=clock.now(), kind="STARTJOB", payload={"job": "kj"}))

        async def kill_once_spawned() -> None:
            while not spawned.exists():
                await asyncio.sleep(0.01)
            engine.inject(Event(at=clock.now(), kind="KILLJOB", payload={"job": "kj"}))

        injector = asyncio.create_task(asyncio.wait_for(kill_once_spawned(), timeout=20.0))
        await engine.run_until_quiescent(datetime.max)
        await injector
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    engine = asyncio.run(scenario())
    assert engine.oracle.store.job["kj"].status == "TERMINATED"
    assert engine.oracle.store.job["kj"].exit_code is None
    assert engine.drops == []
    status = json.loads((run_root / "runs" / "kj.1" / "1" / "status.json").read_text())
    # the KILLJOB's `kill` line: the wrapper's INT ended the command (DL-462, DL-576)
    assert (status["outcome"], status["cause"]) == ("terminated", "kill requested")
    assert status["observed"] == {"outcome": "signaled", "signal": signal.SIGINT}


def _launch() -> Launch:
    """A launch whose reports go nowhere: the DL-356 tests read the process and the spool."""

    class _Ignored:
        def spawn_recorded(self, *_: Any) -> None: ...
        def status_recorded(self, *_: Any) -> None: ...
        def spawn_failed(self, *_: Any) -> None: ...
        def wrapper_exited(self, *_: Any) -> None: ...

    return Launch(_Ignored())


def test_preaborted_launch_preserves_output(tmp_path):
    out, witness = tmp_path / "out", tmp_path / "witness"
    out.write_text("keep\n")
    job = lower_source(
        f"insert_job: j\njob_type: c\ncommand: touch {witness}\nstd_out_file: >{out}\n"
    ).jobs["j"]
    launch = _launch()
    launch.aborted = True
    asyncio.run(
        LocalCommandAdapter().observe(
            job, 1, AdapterContext(clock=RealClock(), run_root=tmp_path), launch
        )
    )
    assert out.read_text() == "keep\n" and not witness.exists()
    assert not (tmp_path / "runs" / "j.1" / "1" / "spawn.json").exists()
    assert launch.proc is not None and launch.proc.returncode == -signal.SIGKILL
    assert launch.lifeline is None


def test_dl356_a_kill_before_the_adapter_first_runs_spawns_nothing(tmp_path: Path) -> None:
    """A cancel that lands before the adapter task's first step never enters
    `run`: no run directory, no wrapper, nothing for a kill step to stop.
    This is the window a loop stall opens between STARTJOB's admission and
    the task's first step (DL-359)."""
    job = lower_source("insert_job: j\njob_type: c\ncommand: sleep 30\n").jobs["j"]
    ctx = AdapterContext(clock=RealClock(), run_root=tmp_path, run_id="rid-early")

    async def scenario() -> None:
        task = asyncio.create_task(LocalCommandAdapter().observe(job, 1, ctx, _launch()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert not (tmp_path / "runs").exists()


def _pad(size: int) -> dict[str, str]:
    """Four environment values that make a spec line about `size` bytes long, each under
    Linux's limit on one argument or environment string."""
    return {f"DSL41_TEST_PAD_{n}": "x" * (size // 4) for n in range(4)}


def _pipe_capacity() -> int:
    """What one write into a fresh pipe with no reader takes: the first write of the spec."""
    read_end, write_end = os.pipe()
    try:
        os.set_blocking(write_end, False)
        return os.write(write_end, b"x" * (1 << 20))
    finally:
        os.close(read_end)
        os.close(write_end)


@pytest.mark.parametrize("size", ["over_high_water", "tail"])
def test_dl356_a_kill_before_the_spec_is_handed_over_prevents_the_launch(
    tmp_path: Path, monkeypatch, size: str
) -> None:
    """A cancel that lands while part of the wrapper's spec line is still queued must stop the
    wrapper before it can launch the command. The wrapper launches only once it reads the
    line's newline, its last byte, which has not reached it, so the adapter kills and reaps the
    wrapper at once, which launched nothing (DL-359, DL-575).

    The wrapper is held before it reads. Over the transport's high-water mark the real `drain`
    waits and the cancel lands there; under it `drain` returns and the cancel lands while the
    launch watches the spool, the tail still queued."""
    marker = tmp_path / "ran"
    job = lower_source(f"insert_job: j\njob_type: c\ncommand: touch {marker}\n").jobs["j"]
    pad = _pad(4 * 65_536 if size == "over_high_water" else _pipe_capacity() + 32_768)
    ctx = AdapterContext(clock=RealClock(), run_root=tmp_path, run_id=str(uuid.uuid4()), env=pad)
    run_dir = tmp_path / "runs" / "j.1" / "1"
    monkeypatch.setenv(PAUSE_ENV, "pre_read")
    launch = _launch()
    watching: list[bool] = []
    watch = LocalCommandAdapter._watch

    async def watched(self: LocalCommandAdapter, *args: Any) -> None:
        watching.append(True)  # `drain` returned
        await watch(self, *args)

    monkeypatch.setattr(LocalCommandAdapter, "_watch", watched)

    async def scenario() -> None:
        task = asyncio.create_task(
            LocalCommandAdapter(grace_seconds=1.0).observe(job, 1, ctx, launch)
        )
        try:
            await _until(lambda: launch.spec_written, "the spec line is written")
            if size == "tail":
                await _until(lambda: bool(watching), "the launch watches the spool")
            assert launch.lifeline is not None
            queued = launch.lifeline.transport.get_write_buffer_size()
            assert queued > 0 and (queued <= 65_536) is (size == "tail")
            assert not launch.spec_sent
            start = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=20.0)
            assert time.monotonic() - start < 3.0  # no grace and no margin
            assert launch.proc is not None
            assert launch.proc.returncode == -signal.SIGKILL, "the wrapper outlived the cancel"
        finally:
            # a red run leaves the wrapper stopped before its read; reap it here
            if launch.proc is not None and launch.proc.returncode is None:
                launch.proc.kill()
                await launch.proc.wait()

    asyncio.run(scenario())
    assert not (run_dir / "spawn.json").exists() and not marker.exists()


def test_a_cancel_after_the_spec_line_reached_the_wrapper_closes_its_lifeline(
    tmp_path: Path, monkeypatch
) -> None:
    """A cancel that lands once the whole spec line is in the pipe: the wrapper may hold it and
    launch, so it is not killed, which could leave a command with no recorder. The adapter
    closes the lifeline instead, and the wrapper starts no command or ends the one it started,
    records `parent lost` and exits 0, within the adapter's bounded wait (DL-575).

    `drain` is the one await on this stretch. It suspends for real only when the spec
    overfills the pipe buffer, so the test holds it open instead."""
    job = lower_source("insert_job: j\njob_type: c\ncommand: sleep 30\n").jobs["j"]
    ctx = AdapterContext(clock=RealClock(), run_root=tmp_path, run_id=str(uuid.uuid4()))
    run_dir = tmp_path / "runs" / "j.1" / "1"
    procs: list[asyncio.subprocess.Process] = []
    real_exec = asyncio.create_subprocess_exec

    async def recording_exec(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real_exec(*args, **kwargs)
        procs.append(proc)
        return proc

    async def scenario() -> None:
        in_drain = asyncio.Event()

        async def held_drain(self: asyncio.StreamWriter) -> None:
            in_drain.set()
            await asyncio.get_running_loop().create_future()  # only a cancel ends it

        monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_exec)
        monkeypatch.setattr(asyncio.StreamWriter, "drain", held_drain)
        launch = _launch()
        task = asyncio.create_task(
            LocalCommandAdapter(grace_seconds=1.0).observe(job, 1, ctx, launch)
        )
        try:
            await asyncio.wait_for(in_drain.wait(), timeout=20.0)
            assert launch.spec_sent  # the whole line is in the kernel's buffer
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=20.0)
            (proc,) = procs
            assert proc.returncode == 0, "the wrapper outlived the cancelled start"
            status = json.loads((run_dir / "status.json").read_text())
            assert (status["outcome"], status["cause"]) == ("terminated", "parent lost")
            # a command it started was ended by the EOF's TERM before the record
            assert (status["observed"] is None) is not (run_dir / "spawn.json").exists()
        finally:
            # a red run leaves the wrapper waiting on stdin; reap it here
            for proc in procs:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

    asyncio.run(scenario())


def _assert_killed_by_the_adapter(run_dir: Path) -> None:
    # the supervisor did launch the command; its wrapper records that a
    # moment after the fork, so a run with no kill can lag the task
    wait_for(lambda: (run_dir / "spawn.json").exists())
    # the kill returns on the exit push, which follows the status record
    assert (run_dir / "status.json").exists(), "the command outlived the cancelled start"
    status = json.loads((run_dir / "status.json").read_text())
    assert status["outcome"] == "signaled", status
    assert status["signal"] == signal.SIGTERM


# --------------------------------------------- 3. FileWatcherAdapter (virtual)


@pytest.mark.parametrize("pattern", ["watched.txt", "*.txt", "watche?.txt"])
def test_fw_lifecycle_absence_below_min_growth_reset_then_two_stable_polls_succeed(
    tmp_path: Path,
    pattern: str,
) -> None:
    """(runner-design ss6 FW adapter, ss15 E6 PENDING): the adapter checks
    immediately at dispatch, then every watch_interval seconds. Absence and
    below-min_size both leave the job RUNNING; growth between two polls
    resets the stability count back to one qualifying poll; only two
    CONSECUTIVE polls at the same qualifying size complete the job (exit 0
    -> SUCCESS). watch_interval: 60 is a virtual-clock instant, never a real
    wait (ss9), so this whole lifecycle runs with no real sleeping."""
    watch_file = tmp_path / "watched.txt"
    text = (
        f"insert_job: fwj\njob_type: f\nwatch_file: {tmp_path / pattern}\n"
        "watch_interval: 60\nwatch_file_min_size: 5\n"
    )

    async def scenario() -> None:
        engine = Engine(
            lower_source(text), clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwj"}))

        await engine.run_until_quiescent(T0 + timedelta(seconds=30))  # immediate check: absent
        assert engine.oracle.store.job["fwj"].status == "RUNNING"

        await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # poll at +60: still absent
        assert engine.oracle.store.job["fwj"].status == "RUNNING"

        watch_file.write_bytes(b"ab")  # 2 bytes: present, below min_size (5)
        await engine.run_until_quiescent(T0 + timedelta(seconds=150))  # poll at +120
        assert engine.oracle.store.job["fwj"].status == "RUNNING"

        watch_file.write_bytes(b"abcdef")  # 6 bytes: qualifies, first such poll
        await engine.run_until_quiescent(T0 + timedelta(seconds=210))  # poll at +180
        assert engine.oracle.store.job["fwj"].status == "RUNNING"

        watch_file.write_bytes(b"abcdefgh")  # grew before the next poll: resets stability
        await engine.run_until_quiescent(T0 + timedelta(seconds=270))  # poll at +240
        assert engine.oracle.store.job["fwj"].status == "RUNNING"

        await engine.run_until_quiescent(T0 + timedelta(seconds=330))  # poll at +300: same size
        assert engine.oracle.store.job["fwj"].status == "SUCCESS"
        assert engine.oracle.store.job["fwj"].exit_code == 0
        await engine.shutdown()

    asyncio.run(scenario())


def test_fw_two_immediately_stable_polls_succeed(tmp_path: Path) -> None:
    """Minimal case, independent of the growth-reset path above: a file
    already at a stable qualifying size before the job starts needs exactly
    two polls -- the immediate dispatch-time check, then the first
    watch_interval poll -- to complete."""
    watch_file = tmp_path / "watched.txt"
    watch_file.write_bytes(b"abcdef")
    text = (
        f"insert_job: fwj3\njob_type: f\nwatch_file: {watch_file}\n"
        "watch_interval: 60\nwatch_file_min_size: 5\n"
    )

    async def scenario() -> None:
        engine = Engine(
            lower_source(text), clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwj3"}))
        await engine.run_until_quiescent(T0)  # only the immediate check has happened
        assert engine.oracle.store.job["fwj3"].status == "RUNNING"
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # poll at +60: same size
        assert engine.oracle.store.job["fwj3"].status == "SUCCESS"
        await engine.shutdown()

    asyncio.run(scenario())


# ------------------------------------- 3a. `fw-existence` switch (DL-258)


@pytest.mark.parametrize("existence", ["stable", "immediate"])
@pytest.mark.parametrize("pattern", ["watched.txt", "*.txt", "watche?.txt"])
def test_fw_existence_with_the_file_already_present(
    tmp_path: Path, pattern: str, existence: str
) -> None:
    """No watch_file_min_size. `stable` (default) still needs the
    dispatch-time check plus one watch_interval poll at the same size --
    test_fw_two_immediately_stable_polls_succeed's lifecycle with no minimum
    size. `immediate` (the vendor reading) completes at the dispatch-time
    check alone, watch_interval ignored."""
    watch_file = tmp_path / "watched.txt"
    watch_file.write_bytes(b"abcdef")
    text = f"insert_job: fwp\njob_type: f\nwatch_file: {tmp_path / pattern}\nwatch_interval: 60\n"

    async def scenario() -> None:
        engine = Engine(
            lower_source(text),
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwp"}))
        await engine.run_until_quiescent(T0)  # only the immediate check has happened
        if existence == "immediate":
            assert engine.oracle.store.job["fwp"].status == "SUCCESS"
        else:
            assert engine.oracle.store.job["fwp"].status == "RUNNING"
            await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # poll at +60
            assert engine.oracle.store.job["fwp"].status == "SUCCESS"
        await engine.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("existence", ["stable", "immediate"])
@pytest.mark.parametrize("pattern", ["watched.txt", "*.txt", "watche?.txt"])
def test_fw_existence_with_the_file_appearing_later(
    tmp_path: Path, pattern: str, existence: str
) -> None:
    """DL-258 (corrected): the vendor's "completes immediately" carve-out is
    narrow -- "the file already exists when the job runs" -- so it only ever
    applies to the run's FIRST poll. Here the file is absent at that first
    poll, so the carve-out's window has already closed by the time it
    appears; `immediate` then needs the same two consecutive stable polls
    `stable` always needed (the watch_interval Attribute page's general
    rule: "the job is considered complete when the watched file reaches the
    minimum size and remains in a steady state ... during the specified
    interval"). This pins the fix against the earlier over-extension, where
    `immediate` completed on ANY first qualifying poll, not just the run's."""
    watch_file = tmp_path / "watched.txt"
    text = f"insert_job: fwl\njob_type: f\nwatch_file: {tmp_path / pattern}\nwatch_interval: 60\n"

    async def scenario() -> None:
        engine = Engine(
            lower_source(text),
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwl"}))
        await engine.run_until_quiescent(T0 + timedelta(seconds=30))  # first poll: absent
        assert engine.oracle.store.job["fwl"].status == "RUNNING"
        watch_file.write_bytes(b"abcdef")
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # poll at +60: appears
        assert engine.oracle.store.job["fwl"].status == "RUNNING"  # first-poll window passed
        await engine.run_until_quiescent(T0 + timedelta(seconds=150))  # poll at +120: same size
        assert engine.oracle.store.job["fwl"].status == "SUCCESS"
        await engine.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("existence", ["stable", "immediate"])
def test_fw_existence_with_a_still_growing_file(tmp_path: Path, existence: str) -> None:
    """No watch_file_min_size, the file grows every poll. `stable` never
    sees two consecutive polls at the same size, so the job stays RUNNING;
    `immediate` does not care about size at all and completes on the first
    poll that sees the file, however much it later grows."""
    watch_file = tmp_path / "watched.txt"
    text = f"insert_job: fwg\njob_type: f\nwatch_file: {watch_file}\nwatch_interval: 60\n"

    async def scenario() -> None:
        engine = Engine(
            lower_source(text),
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwg"}))
        watch_file.write_bytes(b"a")
        await engine.run_until_quiescent(T0)  # immediate check: 1 byte
        if existence == "immediate":
            assert engine.oracle.store.job["fwg"].status == "SUCCESS"
        else:
            assert engine.oracle.store.job["fwg"].status == "RUNNING"
            watch_file.write_bytes(b"ab")
            await engine.run_until_quiescent(T0 + timedelta(seconds=60))  # poll at +60: grew
            assert engine.oracle.store.job["fwg"].status == "RUNNING"
            watch_file.write_bytes(b"abc")
            await engine.run_until_quiescent(T0 + timedelta(seconds=120))  # poll at +120: grew
            assert engine.oracle.store.job["fwg"].status == "RUNNING"
        await engine.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("existence", ["stable", "immediate"])
@pytest.mark.parametrize("pattern", ["watched.txt", "*.txt", "watche?.txt"])
def test_fw_existence_does_not_change_a_job_with_a_minimum_size(
    tmp_path: Path, pattern: str, existence: str
) -> None:
    """`fw-existence` only decides a no-minimum-size watch. A job with
    watch_file_min_size still needs two stable qualifying polls whatever the
    switch says -- test_fw_two_immediately_stable_polls_succeed's lifecycle,
    unchanged under both values."""
    watch_file = tmp_path / "watched.txt"
    watch_file.write_bytes(b"abcdef")
    text = (
        f"insert_job: fwmin\njob_type: f\nwatch_file: {tmp_path / pattern}\n"
        "watch_interval: 60\nwatch_file_min_size: 5\n"
    )

    async def scenario() -> None:
        engine = Engine(
            lower_source(text),
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter(existence=existence)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwmin"}))
        await engine.run_until_quiescent(T0)  # only the immediate check has happened
        assert engine.oracle.store.job["fwmin"].status == "RUNNING"
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))  # poll at +60: same size
        assert engine.oracle.store.job["fwmin"].status == "SUCCESS"
        await engine.shutdown()

    asyncio.run(scenario())


# ----------------------------------------------- 4. result mapping (white-box)


class _StubAdapter:
    """Returns a fixed result (or, for the contract-violation test, a
    deliberately wrong type) regardless of job/run_number -- isolates
    Engine._run_adapter's AdapterResult mapping from any real adapter."""

    def __init__(self, result: AdapterResult) -> None:
        self.result = result

    async def run(self, job_ir: JobIR, run_number: int, ctx: AdapterContext) -> AdapterResult:
        return self.result


_STUB_JIL = "insert_job: sj\njob_type: c\ncommand: x\nmachine: m1\n"


def test_terminated_result_drives_the_store_to_terminated() -> None:
    """(Engine._run_adapter / Terminated docstring): Terminated(cause) maps
    to STATUS TERMINATED -- reserved for kills the wrapper actually
    observed."""

    async def scenario() -> None:
        engine = Engine(
            lower_source(_STUB_JIL),
            clock=VirtualClock(start=T0),
            adapters={"CMD": _StubAdapter(Terminated("killed for test"))},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "sj"}))
        await engine.run_until_quiescent(T0)
        assert engine.oracle.store.job["sj"].status == "TERMINATED"
        await engine.shutdown()

    asyncio.run(scenario())


def test_failed_result_drives_the_store_to_failure() -> None:
    """(Engine._run_adapter / Failed docstring): Failed(cause) maps to
    STATUS FAILURE -- a completion with no raw exit code, never satisfying a
    success-dependent downstream."""

    async def scenario() -> None:
        engine = Engine(
            lower_source(_STUB_JIL),
            clock=VirtualClock(start=T0),
            adapters={"CMD": _StubAdapter(Failed("boom"))},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "sj"}))
        await engine.run_until_quiescent(T0)
        assert engine.oracle.store.job["sj"].status == "FAILURE"
        await engine.shutdown()

    asyncio.run(scenario())


def test_bogus_adapter_result_raises_engine_error_loudly() -> None:
    """(Engine._run_adapter): AdapterResult is int | Terminated | Failed;
    anything else is a contract violation the engine refuses to guess about
    -- it raises EngineError loudly at the next settle rather than silently
    swallowing or misinterpreting it (CLAUDE.md: no silent loss)."""

    async def scenario() -> None:
        engine = Engine(
            lower_source(_STUB_JIL),
            clock=VirtualClock(start=T0),
            adapters={"CMD": _StubAdapter("bogus-result")},  # type: ignore[arg-type]
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "sj"}))
        with pytest.raises(EngineError, match="returned"):
            await engine.run_until_quiescent(T0)
        await engine.shutdown()

    asyncio.run(scenario())


# ------------------------------------------------- 5. process-identity units


def test_pr36a_the_wrapper_spec_carries_the_decision_minted_run_id(tmp_path: Path) -> None:
    """The one seam between the WAL and the spool (DL-118, period-model
    ss2.3): the durable effect minted `run_id`, and `_build_run_spec` must
    hand THAT id to the wrapper, or the log and the run directory would name
    the same process two ways. The fallback mint exists only for the paths
    with no effect behind them (AdapterContext docstring)."""
    from dsl41.runner_adapters import AdapterContext, _build_run_spec

    catalog = lower_source("insert_job: j\njob_type: c\ncommand: x\n")
    job_ir = catalog.jobs["j"]
    bound = AdapterContext(
        clock=VirtualClock(start=T0), run_root=tmp_path / "a", run_id="rid-from-effect"
    )
    _, spec = _build_run_spec(job_ir, 1, bound, grace_seconds=1.0)
    assert spec["run_id"] == "rid-from-effect"

    unbound = AdapterContext(clock=VirtualClock(start=T0), run_root=tmp_path / "b")
    _, legacy = _build_run_spec(job_ir, 1, unbound, grace_seconds=1.0)
    assert uuid.UUID(legacy["run_id"]).version == 4  # effect-less path still mints

    # the fallback keys on `is None`, never on falsiness: an empty id (which
    # the journal gates refuse anyway) must fail loudly downstream rather
    # than silently become a second, minted identity
    empty = AdapterContext(clock=VirtualClock(start=T0), run_root=tmp_path / "c", run_id="")
    _, spec_empty = _build_run_spec(job_ir, 1, empty, grace_seconds=1.0)
    assert spec_empty["run_id"] == ""


def test_a_kill_refuses_a_spawn_record_naming_a_stranger(tmp_path: Path) -> None:
    """DL-118 at the sharpest edge: the spawn record names the process group
    the stop ladder will signal, and the pid-reuse token proves that group is
    ALIVE, not that it is ours. A spoofed record with a live foreign token
    would aim the ladder at a stranger's processes -- refused on identity
    before any process field is read, wherever the tier reads the spool."""
    from dsl41.runner_adapters import spool_record

    run_dir = tmp_path / "j.1"
    run_dir.mkdir()
    (run_dir / "spawn.json").write_text(
        json.dumps({"run_id": "rid-else", "command_pid": os.getpid(), "command_pgid": os.getpid()})
    )
    with pytest.raises(EngineError, match="stranger's record"):
        spool_record(run_dir / "spawn.json", "rid-wal")


def test_spool_names_run_checks_only_the_dimensions_given() -> None:
    """DL-178y: `spool_names_run` is the one owner of the DL-118 identity
    gate -- absent doc, a job/run_number mismatch, or a run_id mismatch are
    each False, but only for a dimension the caller actually supplies. A
    caller that never asks about `run_id` (or `job`/`run_number`) does not
    get a new refusal it did not ask for -- the predicate's whole point is
    that each of the five sites keeps its own checked dimensions."""
    doc = {"job": "j", "run_number": 1, "run_id": "rid"}
    assert spool_names_run(doc) is True  # nothing checked -> named
    assert spool_names_run(None) is False
    assert spool_names_run(doc, job="j", run_number=1) is True
    assert spool_names_run(doc, job="other") is False
    assert spool_names_run(doc, run_number=2) is False
    assert spool_names_run(doc, run_id="rid") is True
    assert spool_names_run(doc, run_id="stranger") is False
    assert spool_names_run(doc, job="j", run_number=1, run_id="rid") is True
    assert spool_names_run(doc, job="j", run_number=1, run_id="stranger") is False


def test_durable_write_leaves_no_temp_file_and_content_matches(tmp_path: Path) -> None:
    """(runner_procid.py durable_write docstring, the DL-41a durability
    liturgy): same-dir temp file, fsync, rename, fsync(directory) -- after
    the call only the final file exists, holding the exact bytes written."""
    target = tmp_path / "sub" / "record.json"
    target.parent.mkdir()
    _procid.durable_write(str(target), b"hello world")
    assert target.read_bytes() == b"hello world"
    assert [p.name for p in target.parent.iterdir()] == [target.name]


def test_start_tokens_match_lstart_within_two_seconds_but_not_beyond() -> None:
    """(start_tokens_match docstring): macOS's `ps -o lstart=` resolves to
    whole seconds, so the PID-reuse guard tolerates +/-2s; beyond that it is
    a different process."""
    base = "lstart:Sat Jul 11 14:19:32 2026"
    within = "lstart:Sat Jul 11 14:19:34 2026"  # +2s: still matches
    beyond = "lstart:Sat Jul 11 14:19:35 2026"  # +3s: does not
    assert _procid.start_tokens_match(base, within) is True
    assert _procid.start_tokens_match(base, beyond) is False


def test_start_tokens_match_ticks_exact_only_and_mixed_forms_never_match() -> None:
    """(start_tokens_match docstring): Linux tick tokens compare exactly (no
    tolerance); a ticks token against an lstart token (or vice versa) never
    matches -- the two platforms' tokens are never comparable."""
    assert _procid.start_tokens_match("ticks:100", "ticks:100") is True
    assert _procid.start_tokens_match("ticks:100", "ticks:101") is False
    assert _procid.start_tokens_match("ticks:100", "lstart:Sat Jul 11 14:19:32 2026") is False
    assert _procid.start_tokens_match("lstart:Sat Jul 11 14:19:32 2026", "ticks:100") is False


# ---------------------------------------------- 6. shared supervisor LIST net


def _list_row(run_id: str, *, alive: bool = True) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "job": "j",
        "run_number": 1,
        "run_dir": "/synthetic/run/j.1",
        "wrapper_pid": 123,
        "wrapper_alive": alive,
        "spawned_at": "2026-09-18T08:00:00+00:00",
        "wrapper_rc": None if alive else 0,
    }


def _list_reply(*, runs: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    """A full `{"ok": true, ...}` LIST reply (supervisor-protocol ss5): the
    client's own `list_runs` parses every field below into
    `SupervisorListSuccess`, so a wire double answering LIST must carry
    them all, defaulted past what a given test does not exercise."""
    return {
        "ok": True,
        "version": 1,
        "supervisor_pid": 0,
        "boot_id": "boot",
        "incarnation": "inc-1",
        "deadman_s": None,
        "lease": None,
        "runs": runs or [],
        **extra,
    }


# ------------------------------------- the client's connection and renewal


class _ScriptedRequests:
    """A `SupervisorClient._request` double. It answers each call from the
    script, raises a scripted exception, and parks once the script is spent."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.commands: list[str] = []
        self.drained = asyncio.Event()

    async def __call__(self, obj: dict[str, Any], *, _connect: bool = True) -> dict[str, Any]:
        self.commands.append(obj["cmd"])
        if not self.script:
            self.drained.set()
            await asyncio.Event().wait()  # parks until the test cancels it
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


_ACK = {"ok": True, "token": 1, "incarnation": "inc-1"}
_RENEWED = {"ok": True, "expires_at": "2026-10-08T00:00:00+00:00"}


class _FreezableSupervisor:
    """A supervisor double on a unix socket. It answers every request with `ok`, and ACQUIRE with
    a fresh token. While `frozen` it reads each request and never replies, which is what a stopped
    supervisor's peer sees: the kernel takes the connection and the bytes, and no answer comes.
    A frozen stub still answers once each command listed in `answer_while_frozen`. `delay_s`
    holds the reply to each listed command that long. `reply_once` answers the next request of
    a command with the given reply instead. `push` writes to the connection the last ACQUIRE
    came on, as the supervisor pushes to the lease holder."""

    def __init__(self) -> None:
        self.frozen = False
        self.answer_while_frozen: list[str] = []
        self.delay_s: dict[str, float] = {}
        self.reply_once: dict[str, dict[str, Any]] = {}
        self.incarnation = "inc-1"
        self.requests: list[dict[str, Any]] = []
        self.connections = 0
        self.received: list[str] = []
        self.unanswered: list[str] = []
        self.answered: list[str] = []
        self._holder: asyncio.StreamWriter | None = None
        self._token = 0

    async def push(self, obj: dict[str, Any]) -> None:
        assert self._holder is not None
        self._holder.write(json.dumps(obj).encode("utf-8") + b"\n")
        await self._holder.drain()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while line := await reader.readline():
                request = json.loads(line)
                cmd = request["cmd"]
                self.requests.append(request)
                self.received.append(cmd)
                if self.frozen:
                    if cmd not in self.answer_while_frozen:
                        self.unanswered.append(cmd)
                        continue
                    self.answer_while_frozen.remove(cmd)
                resp: dict[str, Any] = {"ok": True, "incarnation": self.incarnation}
                await asyncio.sleep(self.delay_s.get(cmd, 0.0))
                if cmd in self.reply_once:
                    resp = self.reply_once.pop(cmd)
                elif cmd == "ACQUIRE":
                    self._token += 1
                    resp["token"] = self._token
                    self._holder = writer
                self.answered.append(cmd)  # before the client can read the reply
                writer.write(json.dumps(resp).encode("utf-8") + b"\n")
                await writer.drain()
        except OSError:
            pass  # the client poisoned this connection mid-reply
        finally:
            # a handler that ends on EOF and leaves its writer open makes
            # 3.12's Server.wait_closed() wait for it forever (DL-45)
            writer.close()


async def _serve_freezable(short_root: Path) -> tuple[_FreezableSupervisor, asyncio.Server]:
    stub = _FreezableSupervisor()
    server = await asyncio.start_unix_server(stub.handle, path=str(short_root / "supervisor.sock"))
    return stub, server


async def _until(predicate: Callable[[], bool], why: str, within_s: float = 10.0) -> None:
    deadline = time.monotonic() + within_s
    while not predicate():
        assert time.monotonic() < deadline, why
        await asyncio.sleep(0.005)


def test_fw_glob_streaks_are_per_path_and_identity(tmp_path: Path) -> None:
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    catalog = lower_source(
        f"insert_job: w\njob_type: f\nwatch_file: {tmp_path}/*.csv\nwatch_interval: 60\n"
    )

    async def scenario():
        engine = Engine(
            catalog, clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
        a.write_text("same")
        await engine.run_until_quiescent(T0)
        replacement = tmp_path / "replacement"
        replacement.write_text("same")
        replacement.replace(a)
        b.write_text("same")
        await engine.run_until_quiescent(T0 + timedelta(seconds=60))
        assert engine.oracle.store.job["w"].status == "RUNNING"
        a.unlink()
        b.write_text("changed")
        await engine.run_until_quiescent(T0 + timedelta(seconds=120))
        assert engine.oracle.store.job["w"].status == "RUNNING"
        a.write_text("same")
        b.write_text("changed again")
        await engine.run_until_quiescent(T0 + timedelta(seconds=180))
        assert engine.oracle.store.job["w"].status == "RUNNING"
        b.write_text("still changing")
        await engine.run_until_quiescent(T0 + timedelta(seconds=240))
        assert engine.oracle.store.job["w"].status == "SUCCESS"
        await engine.shutdown()

    asyncio.run(scenario())


def test_fw_glob_question_mark_and_hidden_names(tmp_path: Path) -> None:
    from dsl41.runner_adapters import observe_pattern

    for name in ("a.csv", "ab.csv", ".a.csv"):
        (tmp_path / name).touch()
    assert [Path(o.path).name for o in observe_pattern(str(tmp_path / "?.csv"), 0)] == ["a.csv"]
    assert [Path(o.path).name for o in observe_pattern(str(tmp_path / "*.csv"), 0)] == [
        "a.csv",
        "ab.csv",
    ]
    assert [Path(o.path).name for o in observe_pattern(str(tmp_path / ".*"), 0)] == [".a.csv"]


def test_fw_glob_ignores_non_utf8_match(tmp_path: Path, monkeypatch, caplog) -> None:
    from dsl41 import runner_adapters as adapters

    valid = tmp_path / "valid.csv"
    ignored = str(tmp_path / "bad\udcff.csv")
    stat_source = tmp_path / "stat-source"
    stat_source.write_text("data")
    ignored_stat = stat_source.stat()
    original_stat = adapters.os.stat
    monkeypatch.setattr(
        adapters.os,
        "stat",
        lambda path, *args, **kwargs: (
            ignored_stat if path == ignored else original_stat(path, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(adapters.glob, "iglob", lambda pattern: iter([ignored, str(valid)]))
    catalog = lower_source(
        f"insert_job: w\njob_type: f\nwatch_file: {tmp_path}/*.csv\nwatch_interval: 60\n"
    )
    root = tmp_path / "run"

    async def scenario():
        engine = start_run(
            catalog, root, clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        try:
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
            await engine.run_until_quiescent(T0 + timedelta(seconds=60))
            assert engine.oracle.store.job["w"].status == "RUNNING"
            valid.write_text("data")
            await engine.run_until_quiescent(T0 + timedelta(seconds=120))
            assert engine.oracle.store.job["w"].status == "RUNNING"
            await engine.run_until_quiescent(T0 + timedelta(seconds=180))
            assert engine.oracle.store.job["w"].status == "SUCCESS"
        finally:
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(scenario())
    records = [
        json.loads(line) for line in (root / "runs/w.1/watch.jsonl").read_bytes().splitlines()
    ]
    assert [r["files"] for r in records[1:3]] == [[], []]
    assert all(f["path"] == str(valid) for r in records[1:] for f in r["files"])
    warnings = [
        r for r in caplog.records if r.name == adapters.__name__ and "non-UTF-8" in r.message
    ]
    assert len(warnings) == 1
