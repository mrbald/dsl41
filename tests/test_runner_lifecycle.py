"""Phase 11b lifecycle-tier tests: the wrapper crash matrix and resume.

Normative spec: docs/runner-design.md ss6a/ss7/ss13 (DL-41a) and
docs/supervisor-protocol.md (the frozen spool format). DL-42 item 8 pins
the phase-boundary kill matrix exercised here via the wrapper's
DSL41_WRAPPER_TEST_PAUSE scaffolding: the wrapper SIGSTOPs itself at a
named boundary, the test SIGKILLs (or SIGCONTs) it there, and the
restart's observation (the attempt chart, `runner_startup._observe`)
must report what actually happened -- truthfully, never guessed. The
"post-fork pre-exec" boundary from DL-42 is covered by post_spawn_pre_record: from the recorder's point
of view both mean "command pid exists, spawn.json does not" (wrapper
docstring).

House style: process-level tests spawn the wrapper BY FILE PATH exactly as
the engine does; the restart's reading of fabricated spools is tested in
test_engine_stops_branches.py and test_store_wiring.py. The
crash-recovery integration test drives a real engine subprocess (tests/runner_crash_driver.py) and SIGKILLs it mid-run --
that single test also proves the lifeline fd-hygiene invariant through
the real adapter path: two concurrently spawned wrappers must BOTH see
EOF when the engine dies, which a leaked write end would prevent.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from proc_pipes import close_pipes

if not sys.platform.startswith(("linux", "darwin")):  # pragma: no cover
    pytest.skip("lifecycle tier is POSIX-only", allow_module_level=True)

from subprocess_harness import mypy_report
from wrapper_harness import run_wrapper, start_wrapper

from dsl41 import runner_procid, runner_wrapper
from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.reload_diff import catalog_hash_v2 as catalog_hash
from dsl41.runner import Engine
from dsl41.runner_adapters import Failed, FakeAdapter, LocalCommandAdapter, Terminated
from dsl41.runner_clock import RealClock, VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_journal import Journal, read_journal, read_records, replay_inputs
from dsl41.runner_startup import resume_run, start_run

WRAPPER = Path(runner_wrapper.__file__)
PROCID = Path(runner_procid.__file__)
DRIVER = Path(__file__).parent / "runner_crash_driver.py"


def wait_for(predicate, timeout_s: float = 10.0, interval_s: float = 0.05):
    """Poll until predicate() is truthy; return its value. Loud on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError(f"timed out after {timeout_s}s waiting for {predicate}")


def read_json(path: Path) -> dict:
    with path.open() as f:
        return json.load(f)


def proc_state(pid: int) -> str:
    """First letter of the process state ('T' = stopped), '' if gone."""
    out = subprocess.run(
        ["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return out.stdout.strip()[:1]


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def spawn_wrapper(
    run_dir: Path,
    command: str,
    *,
    grace_seconds: float = 2.0,
    pause: str | None = None,
) -> tuple[subprocess.Popen, int]:
    """Spawn the wrapper exactly as the engine does (file path, the spec as
    the first line of stdin, the same pipe kept as the lifeline, DL-575).
    Returns (wrapper Popen, lifeline write fd) -- the caller owns the write
    end, per the fd-hygiene invariant."""
    spec = {
        "version": runner_procid.SPEC_VERSION,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "job": run_dir.name.rsplit(".", 1)[0],
        "run_number": int(run_dir.name.rsplit(".", 1)[1]),
        "command": command,
        "run_dir": str(run_dir),
        "stdout_path": str(run_dir / "out.log"),
        "stderr_path": str(run_dir / "err.log"),
        "stdin_path": None,
        "grace_seconds": grace_seconds,
    }
    env = dict(os.environ)
    if pause:
        env[runner_wrapper.PAUSE_ENV] = pause
    else:
        env.pop(runner_wrapper.PAUSE_ENV, None)
    return start_wrapper(spec, env=env)


# --------------------------------------------------------- import boundary


def is_type_checking(test: ast.expr) -> bool:
    """`if TYPE_CHECKING:`, in either spelling."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _collect_runtime_imports(node: ast.AST, imported: set[str]) -> None:
    if isinstance(node, ast.If) and is_type_checking(node.test):
        for stmt in node.orelse:  # the else branch is the one that runs
            _collect_runtime_imports(stmt, imported)
        return
    if isinstance(node, ast.Import):
        imported.update(alias.name.partition(".")[0] for alias in node.names)
        return
    if isinstance(node, ast.ImportFrom):
        assert node.level == 0, "relative imports would reach into dsl41"
        assert node.module is not None
        imported.add(node.module.partition(".")[0])
        return
    for child in ast.iter_child_nodes(node):
        _collect_runtime_imports(child, imported)


def module_imports(path: Path) -> set[str]:
    """Top-level names a source file imports AT RUNTIME, read off the file
    itself (never by importing it -- the boundary is a property of what is on
    disk). The body of an `if TYPE_CHECKING:` does not count and its `else:`
    does: that branch is erased before the process starts, so the type-time
    alias `from dsl41.runner_procid import ...` the two by-path modules carry
    (DL-72) is not a runtime dependency on dsl41, while a real one -- at any
    nesting -- still is."""
    imported: set[str] = set()
    _collect_runtime_imports(ast.parse(path.read_text(encoding="utf-8")), imported)
    return imported


def procid_import_branches(path: Path) -> tuple[list[str], list[str]]:
    """The (type-time, runtime) halves of a by-path module's runner_procid
    import pair -- `if TYPE_CHECKING: from dsl41.runner_procid import ...` /
    `else: from runner_procid import ...` (DL-72) -- as sorted name lists."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.If) and is_type_checking(node.test)):
            continue
        type_time = [
            alias.name
            for stmt in node.body
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "dsl41.runner_procid"
            for alias in stmt.names
        ]
        runtime = [
            alias.name
            for stmt in node.orelse
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "runner_procid"
            for alias in stmt.names
        ]
        if type_time or runtime:
            return sorted(type_time), sorted(runtime)
    raise AssertionError(f"{path.name} has no TYPE_CHECKING runner_procid import pair")


def test_wrapper_imports_are_stdlib_only() -> None:
    """DL-42 item 3: the wrapper is the future extraction boundary; its
    dumbness is a correctness property. Nothing from dsl41, nothing
    third-party -- enforced, not asserted. Its one non-stdlib RUNTIME import
    is the sibling stdlib-only runner_procid (DL-72), held to the same rule
    here; the type-time alias of the same file is not an import the process
    ever performs (see test_wrapper_procid_calls_are_type_checked)."""
    non_stdlib = sorted(module_imports(WRAPPER) - set(sys.stdlib_module_names))
    assert non_stdlib == ["runner_procid"], f"wrapper imports outside stdlib: {non_stdlib}"
    procid = sorted(module_imports(PROCID) - set(sys.stdlib_module_names))
    assert procid == [], f"runner_procid imports outside stdlib: {procid}"


def test_wrapper_procid_calls_are_type_checked() -> None:
    """DL-72's recorded residue, closed. mypy maps the sibling as
    dsl41.runner_procid and cannot also see it under its top-level name, so
    the by-path import alone left every helper call in this file Any-typed --
    in a file that kills process groups. The TYPE_CHECKING alias names the
    module mypy knows; both halves must import the same helpers, or the
    static types describe an import that does not happen."""
    type_time, runtime = procid_import_branches(WRAPPER)
    assert type_time == runtime
    assert "proc_start_token" in runtime  # the start token `spawn.json` records


def test_type_checking_alias_is_what_types_the_by_path_helpers(tmp_path: Path) -> None:
    """Why the construct above, and not the bare by-path import it replaced
    (DL-72): over the same deliberately wrong call, the old shape's
    import-not-found ignore makes the helper Any and mypy says nothing; the
    alias resolves the real module and reports both arguments. Pinned on a
    snippet -- the two files' own shape is pinned by the tests either side."""
    # located, never imported: pulling mypy into THIS process would leave its
    # module graph resident for every later test. One invocation over both
    # probes, for the same reason -- a mypy run is the heaviest thing in this
    # file, and the textual pilot tests downstream are timing-sensitive.
    bad_call = 'killpg_quiet("not-an-int", "nor-this")\n'
    (tmp_path / "aliased.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from dsl41.runner_procid import killpg_quiet\n"
        "else:\n"
        "    from runner_procid import killpg_quiet\n" + bad_call,
        encoding="utf-8",
    )
    (tmp_path / "bare.py").write_text(
        "from runner_procid import killpg_quiet  # type: ignore[import-not-found]\n" + bad_call,
        encoding="utf-8",
    )
    report = mypy_report(tmp_path, tmp_path / "aliased.py", tmp_path / "bare.py")
    errors = [line for line in report.splitlines() if "[arg-type]" in line]
    assert len(errors) == 2, report  # both arguments of the aliased call...
    assert all("aliased.py" in line for line in errors), report  # ...and only there


def test_wrapper_records_under_pythonsafepath(tmp_path: Path, monkeypatch) -> None:
    """DL-72: the wrapper reaches runner_procid as a plain top-level module
    via its own directory on sys.path[0] -- exactly the entry PYTHONSAFEPATH=1
    strips. Without the guard the recorder would not even start; with it the
    outcome is recorded as always."""
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    run_dir = tmp_path / "safepath.1"
    run_dir.mkdir()
    proc, lifeline_w = spawn_wrapper(run_dir, "exit 5")
    assert proc.wait(timeout=10) == 0
    os.close(lifeline_w)
    status = read_json(run_dir / "status.json")
    assert status["outcome"] == "exited" and status["exit_code"] == 5


def test_importing_the_engine_leaves_sys_path_untouched() -> None:
    """DL-72: the wrapper and the supervisor prepend their own directory to
    reach runner_procid by top-level name, but the engine imports BOTH of them
    as ordinary package modules (for __file__). A library must
    not leave its package directory on the importing process's sys.path -- there
    it would shadow top-level names (ir, cli, viz, ...) for the whole process.
    The guard therefore adds only what is missing and takes it back off."""
    probe = (
        "import sys; before = list(sys.path)\n"
        "import dsl41.runner\n"
        "assert sys.path == before, [p for p in sys.path if p not in before]\n"
    )
    subprocess.run([sys.executable, "-c", probe], check=True)


# ------------------------------------------------------ wrapper happy paths


def test_wrapper_records_natural_exit_and_appends_stdout(tmp_path: Path) -> None:
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    (run_dir / "out.log").write_text("pre-existing\n")  # vendor APPENDS
    proc, lifeline_w = spawn_wrapper(run_dir, "echo hello; exit 7")
    assert proc.wait(timeout=10) == 0
    os.close(lifeline_w)
    spawn = read_json(run_dir / "spawn.json")
    status = read_json(run_dir / "status.json")
    assert status["outcome"] == "exited"
    assert status["exit_code"] == 7
    assert status["job"] == "j1" and status["run_number"] == 1
    assert (run_dir / "out.log").read_text() == "pre-existing\nhello\n"
    # ss6a duty 1: the command's own pgid, the wrapper outside it
    assert spawn["command_pgid"] == spawn["command_pid"] != spawn["wrapper_pid"]
    assert spawn["boot_id"] == runner_procid.current_boot_id()


def test_wrapper_survives_external_group_kill_and_records_signal(tmp_path: Path) -> None:
    """DL-41a item 2 (the review-found bug, fixed in design): kill(-pgid)
    must never kill the recorder before it records."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    proc, lifeline_w = spawn_wrapper(run_dir, "sleep 30")
    wait_for(lambda: (run_dir / "spawn.json").exists())
    spawn = read_json(run_dir / "spawn.json")
    os.killpg(spawn["command_pgid"], signal.SIGKILL)
    assert proc.wait(timeout=10) == 0  # the wrapper lived to record
    os.close(lifeline_w)
    status = read_json(run_dir / "status.json")
    assert status["outcome"] == "signaled"
    assert status["signal"] == signal.SIGKILL


@pytest.mark.parametrize("group_signal", [signal.SIGUSR1, signal.SIGUSR2])
def test_wrapper_survives_sigusr1_and_sigusr2_and_still_records(
    tmp_path: Path, group_signal: signal.Signals
) -> None:
    """supervisor-protocol ss4 duty 2 (DL-229): the recorder ignores SIGUSR1
    and SIGUSR2, whose default action would end it with no `status.json`.
    The command does not inherit either disposition: each signal, sent to
    its group, ends it, and the wrapper lives to record that signal."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    proc, lifeline_w = spawn_wrapper(run_dir, "sleep 30")
    wait_for(lambda: (run_dir / "spawn.json").exists())
    spawn = read_json(run_dir / "spawn.json")
    os.kill(proc.pid, signal.SIGUSR1)
    os.kill(proc.pid, signal.SIGUSR2)
    os.killpg(spawn["command_pgid"], group_signal)
    assert proc.wait(timeout=10) == 0  # the wrapper lived to record
    os.close(lifeline_w)
    status = read_json(run_dir / "status.json")
    assert status["outcome"] == "signaled"
    assert status["signal"] == group_signal


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", True),
        ("version", 2.0),
        ("version", "2"),
        pytest.param("lifeline_fd", 3, id="lifeline_fd-an-unknown-field"),
        ("grace_seconds", -1.0),
        ("grace_seconds", True),
        ("grace_seconds", "10"),
        ("grace_seconds", float("inf")),
        ("grace_seconds", float("nan")),
        pytest.param("grace_seconds", 10**400, id="grace_seconds-huge-int"),
        pytest.param("grace_seconds", -(10**400), id="grace_seconds-huge-negative-int"),
    ],
)
def test_wrapper_refuses_mistyped_spec_field_before_spawning(
    tmp_path: Path, field: str, value: object
) -> None:
    """supervisor-protocol ss4 step 6 (DL-229): a mistyped `version` or
    `grace_seconds` exits 2 before anything spawns; `true` and `2.0` are not
    the integer 2. A `lifeline_fd` is an unknown field: stdin is the lifeline
    (DL-575)."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    marker = run_dir / "ran.txt"
    spec = {
        "version": runner_procid.SPEC_VERSION,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "job": "j1",
        "run_number": 1,
        "command": f"echo ran > {marker}",
        "run_dir": str(run_dir),
        "stdout_path": str(run_dir / "out.log"),
        "stderr_path": str(run_dir / "err.log"),
        "stdin_path": None,
        "grace_seconds": 1.0,
        field: value,
    }
    env = {k: v for k, v in os.environ.items() if k != runner_wrapper.PAUSE_ENV}
    done = run_wrapper(spec, env=env, timeout=10)
    assert done.returncode == 2, done.stderr
    assert field.encode() in done.stderr  # the refusal names the field
    assert not (run_dir / "spawn.json").exists()
    assert not (run_dir / "status.json").exists()
    assert not marker.exists()


def test_wrapper_graceful_sigterm_reaches_command_on_parent_loss(tmp_path: Path) -> None:
    """The SIG_IGN-inheritance regression (found by the 11b smoke): the
    wrapper ignores SIGTERM for itself, but the command must NOT inherit
    that disposition through exec -- parent loss must kill the command with
    the graceful SIGTERM, not the SIGKILL escalation."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE)\n"
        "p.stdin.write(sys.argv[2].encode() + b'\\n'); p.stdin.flush()\n"
        "print('READY', flush=True)\n"
        "time.sleep(60)\n"
    )
    spec = {
        "version": runner_procid.SPEC_VERSION,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "job": "j1",
        "run_number": 1,
        "command": "sleep 30",
        "run_dir": str(run_dir),
        "stdout_path": str(run_dir / "out.log"),
        "stderr_path": str(run_dir / "err.log"),
        "stdin_path": None,
        "grace_seconds": 5.0,
    }
    parent = subprocess.Popen(
        [sys.executable, "-c", code, str(WRAPPER), json.dumps(spec)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert parent.stdout is not None
    assert parent.stdout.readline().strip() == "READY"
    wait_for(lambda: (run_dir / "spawn.json").exists())
    os.kill(parent.pid, signal.SIGKILL)  # lifeline EOF fires even under -9
    parent.wait()
    close_pipes(parent)
    status = wait_for(
        lambda: (run_dir / "status.json").exists() and read_json(run_dir / "status.json")
    )
    assert status["outcome"] == "terminated"
    assert status["cause"] == "parent lost"
    assert status["observed"] == {"outcome": "signaled", "signal": signal.SIGTERM}
    spawn = read_json(run_dir / "spawn.json")
    # status.json lands BEFORE the wrapper reaps: the command may still be a
    # zombie (kill(pid, 0) succeeds) for an instant on a slow box
    wait_for(lambda: not pid_alive(spawn["command_pid"]))


def test_lifeline_write_end_leaks_nowhere(tmp_path: Path) -> None:
    """ss6a fd-hygiene invariant, the design-named leak test: one parent
    spawns TWO wrappers; a write end leaked into the sibling (or either
    command) would keep the pipe open past the parent's death and silently
    disable parent-loss detection. Kill the parent -9: BOTH must EOF and
    record."""
    dirs = [tmp_path / "a.1", tmp_path / "b.1"]
    for d in dirs:
        d.mkdir()
    code = (
        "import subprocess, sys, time\n"
        "wrappers = []\n"
        "for spec_json in sys.argv[2:]:\n"
        "    p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE)\n"
        "    p.stdin.write(spec_json.encode() + b'\\n'); p.stdin.flush()\n"
        "    wrappers.append(p)\n"
        "print('READY', flush=True)\n"
        "time.sleep(60)\n"
    )
    specs = [
        json.dumps(
            {
                "version": runner_procid.SPEC_VERSION,
                "run_id": "00000000-0000-4000-8000-000000000001",
                "job": d.name.split(".")[0],
                "run_number": 1,
                "command": "sleep 60",
                "run_dir": str(d),
                "stdout_path": str(d / "out.log"),
                "stderr_path": str(d / "err.log"),
                "stdin_path": None,
                "grace_seconds": 2.0,
            }
        )
        for d in dirs
    ]
    parent = subprocess.Popen(
        [sys.executable, "-c", code, str(WRAPPER), *specs],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert parent.stdout is not None
    assert parent.stdout.readline().strip() == "READY"
    for d in dirs:
        wait_for(lambda d=d: (d / "spawn.json").exists())
    os.kill(parent.pid, signal.SIGKILL)
    parent.wait()
    close_pipes(parent)
    for d in dirs:
        status = wait_for(lambda d=d: (d / "status.json").exists() and read_json(d / "status.json"))
        assert status["outcome"] == "terminated", (d.name, status)
        assert status["cause"] == "parent lost"


def test_dl210_u2_same_period_resume_preserves_the_trace_prefix(tmp_path: Path) -> None:
    """A TUI cursor remains valid after replay, including a later appended trace."""
    from datetime import timedelta

    from dsl41.oracle_state import Event
    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import VirtualClock
    from dsl41.runner_startup import start_run

    catalog = lower_source("insert_job: prefix_job\njob_type: c\ncommand: x\n")
    started = datetime(2026, 7, 1, 8, 0)
    run_root = tmp_path / "run"

    async def scenario() -> None:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=started),
            adapters={"CMD": FakeAdapter()},
        )
        try:
            engine.inject(Event(at=started, kind="STARTJOB", payload={"job": "prefix_job"}))
            await engine.run_until_quiescent(started + timedelta(seconds=1))
            assert engine.oracle.store.job["prefix_job"].status == "SUCCESS"
            before = [entry.model_dump() for entry in engine.oracle.trace()]
            assert before
            baseline = engine.baseline_id
        finally:
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

        resumed = await resume_run(
            catalog,
            run_root,
            clock=VirtualClock(start=started + timedelta(seconds=2)),
            adapters={"CMD": FakeAdapter()},
        )
        try:
            assert resumed.baseline_id == baseline
            assert [entry.model_dump() for entry in resumed.oracle.trace()] == before
            resumed.inject(
                Event(
                    at=started + timedelta(seconds=3),
                    kind="STARTJOB",
                    payload={"job": "prefix_job"},
                )
            )
            await resumed.run_until_quiescent(started + timedelta(seconds=4))
            after = [entry.model_dump() for entry in resumed.oracle.trace()]
            assert len(after) > len(before)
            assert after[: len(before)] == before
        finally:
            await resumed.shutdown()
            assert resumed.journal is not None
            resumed.journal.close()

    asyncio.run(scenario())


def test_sigkill_engine_midrun_then_resume(tmp_path: Path) -> None:
    """The flagship 11b test: a real engine (RealClock + wrapper adapters)
    is SIGKILLed mid-run. Tethered semantics record everything: the fast
    job's completion is already in the store; both slow jobs' wrappers see
    lifeline EOF, kill their commands, and record 'parent lost'. The restart
    settles each open attempt from its spool: the fast one is long closed,
    and each slow one was stopped by the lifeline, so the interruption rule
    runs it again as attempt 2 of the same run with the same invocation
    (DL-424), and the oracle is told nothing. Because the two slow wrappers
    were spawned concurrently by one engine, both EOFing also proves the
    lifeline fd-hygiene invariant through the real adapter path."""
    run_root = tmp_path / "run"
    driver = subprocess.Popen(
        [sys.executable, str(DRIVER), str(run_root)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert driver.stdout is not None
        assert driver.stdout.readline().strip() == "DRIVER-READY"

        def fast_completion_recorded() -> bool:
            return any(
                r.get("rec") == "input"
                and r.get("kind") == "STATUS"
                and (r.get("payload") or {}).get("job") == "fast"
                for r in read_journal(run_root)
            )

        # wait until the fast completion is recorded and both slows dispatched
        wait_for(fast_completion_recorded)
        for job in ("slow_one", "slow_two"):
            wait_for(lambda job=job: (run_root / "runs" / f"{job}.1" / "1" / "spawn.json").exists())
        os.kill(driver.pid, signal.SIGKILL)
        driver.wait()
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.wait()
        close_pipes(driver)

    # tethered: both wrappers record parent-lost kills without any help
    for job in ("slow_one", "slow_two"):
        status = wait_for(
            lambda job=job: (
                (run_root / "runs" / f"{job}.1" / "1" / "status.json").exists()
                and read_json(run_root / "runs" / f"{job}.1" / "1" / "status.json")
            )
        )
        assert status["outcome"] == "terminated"
        assert status["cause"] == "parent lost"
        spawn = read_json(run_root / "runs" / f"{job}.1" / "1" / "spawn.json")
        wait_for(lambda: not pid_alive(spawn["command_pid"]))  # zombie until the wrapper reaps

    from runner_crash_driver import CRASH_JIL

    from dsl41.runner_journal import read_records

    catalog = lower_source(CRASH_JIL)

    async def resume() -> dict[str, str]:
        from datetime import datetime

        engine = await resume_run(
            catalog,
            run_root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=2.0)},
            grace_seconds=2.0,
        )
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        for job in ("slow_one", "slow_two"):
            spawned = run_root / "runs" / f"{job}.1" / "2" / "spawn.json"
            while not spawned.exists():
                await asyncio.sleep(0.05)
        statuses = {job: rt.status for job, rt in engine.oracle.store.job.items()}
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return statuses

    statuses = asyncio.run(resume())
    assert statuses == {"fast": "SUCCESS", "slow_one": "RUNNING", "slow_two": "RUNNING"}

    stored = [record for _, record in read_records(run_root)]
    outcomes = {r.payload["job"]: r.payload for r in stored if r.kind == "outcome"}
    assert outcomes["fast"]["outcome"] == "natural"
    for job in ("slow_one", "slow_two"):
        assert outcomes[job]["outcome"] == "stopped"
        assert outcomes[job]["status"]["cause"] == "parent lost"
        assert "ended_at" in outcomes[job]["status"]  # true end time (ss7)
        [plan] = [
            r.payload
            for r in stored
            if r.kind == "follow_up"
            and r.payload.get("event") == "plan"
            and r.payload["job"] == job
        ]
        assert plan["plan"] == "rerun"
        [first, second] = [
            r.payload for r in stored if r.kind == "dispatch" and r.payload["job"] == job
        ]
        assert (first["ordinal"], second["ordinal"]) == (1, 2)
        assert second["attempt"] == plan["steps"][0]["attempt"] != first["attempt"]
        # Attempt identity and AUTORUN change with the ordinal (DL-431, DL-447).
        per_attempt = {"DSL41_ATTEMPT", "DSL41_COOKIE", "AUTORUN", "DSL41_RUN"}
        assert first["env"]["AUTORUN"] == f"{first['first_dispatch_seq']}-1"
        assert second["env"]["AUTORUN"] == f"{first['first_dispatch_seq']}-2"
        assert {k: v for k, v in second["env"].items() if k not in per_attempt} == {
            k: v for k, v in first["env"].items() if k not in per_attempt
        }
    # the oracle is told nothing about an interruption
    assert not [r for r in stored if r.kind == "input" and r.payload.get("source") == "reconcile"]


def _cookie_of(pid: int) -> str:
    """The `DSL41_COOKIE` a live process carries. Linux only: it reads /proc."""
    for item in (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0"):
        if item.startswith(b"DSL41_COOKIE="):
            return item.split(b"=", 1)[1].decode()
    raise AssertionError(f"pid {pid} carries no cookie")


def _cookie_carriers(cookie: str) -> list[int]:
    """Pids whose environment carries `DSL41_COOKIE=<cookie>`. Linux only: it reads /proc."""
    needle = f"DSL41_COOKIE={cookie}".encode()
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        with contextlib.suppress(OSError):
            if needle in (entry / "environ").read_bytes().split(b"\0"):
                found.append(int(entry.name))
    return found


def test_bug56_a_wrapper_killed_while_the_engine_lives_leaves_nothing_of_its_attempt(
    tmp_path: Path,
) -> None:
    """BUG-56, the live half: the wrapper is SIGKILLed and the engine lives. The command
    ignores TERM, has a child in its group and an escapee in a session of its own. A wrapper
    the engine did not kill that exits with no record is lost: on Linux the processes carrying
    its attempt's marker, the command, its child and the escapee, are read twice and KILLed;
    off Linux nothing is looked for, so nothing is asserted there (DL-576).

    What the contract says, and this pins:
    - wrapper-protocol.md s3 (the evidence table): "No readable record (wrapper gone,
      unread version, or restart)" is attempt outcome `unobservable`, consumer action "Apply
      the interruption rule". The outcome's cause is `wrapper_lost`: the attempt took no stop.
    - runner-design.md s7 (the interruption rule): `rerun` is "dispatch the next attempt of
      the same live run. The oracle receives no completion", so the job stays RUNNING.
    - DL-576: the drain closes the second attempt's pipe, and its wrapper ends its group; the
      escapee left the group, so no stop reaches it.
    """
    run_root = tmp_path / "run"
    script = tmp_path / "job.sh"
    escape = tmp_path / "escape.py"
    escape.write_text(
        "import os, sys, time\nos.setsid()\nopen(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    # each attempt records its pids in files of its own, named by its ordinal (DSL41_ATTEMPT)
    script.write_text(
        "trap '' TERM\n"
        f"sleep 300 &\necho $! > {tmp_path}/child.$DSL41_ATTEMPT\n"
        f"{sys.executable} {escape} {tmp_path}/escapee.$DSL41_ATTEMPT &\n"
        "wait\n"
    )

    def recorded(kind: str, ordinal: int) -> int | None:
        """The pid an attempt's script wrote, once the file has its content."""
        with contextlib.suppress(OSError, ValueError):
            return int((tmp_path / f"{kind}.{ordinal}").read_text())
        return None

    # `exec`, so the script is the group's leader on every /bin/sh: dash forks for `-c`
    text = f"insert_job: j\njob_type: c\ncommand: exec /bin/sh {script}\n"
    grace = EngineSettings(grace_term_s=0.5, grace_kill_s=1.0)
    settle_s = grace.grace_term_s + grace.grace_kill_s + 10.0
    on_linux = sys.platform.startswith("linux")

    def alive(pid: int) -> bool:
        return pid_alive(pid) and not runner_procid.proc_is_zombie(pid)

    def group_gone(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        return False

    def outcomes() -> list[dict]:
        return [r.payload for _, r in read_records(run_root) if r.kind == "outcome"]

    async def until(predicate, timeout_s: float = settle_s) -> None:
        async with asyncio.timeout(timeout_s):
            while not predicate():
                await asyncio.sleep(0.02)

    async def scenario() -> tuple[dict, dict, str, list[str]]:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=grace.grace_term_s)},
            hold_open=True,
            settings=grace,
        )
        loop = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
        first_spool = run_root / "runs" / "j.1" / "1"
        second_spool = run_root / "runs" / "j.1" / "2"
        try:
            await until(
                lambda: (
                    (first_spool / "spawn.json").exists()
                    and recorded("child", 1) is not None
                    and recorded("escapee", 1) is not None
                )
            )
            first = read_json(first_spool / "spawn.json")
            child, escapee = recorded("child", 1), recorded("escapee", 1)
            assert child is not None and escapee is not None
            assert first["wrapper_pid"] not in (first["command_pid"], child, escapee)
            assert first["command_pgid"] == first["command_pid"]
            assert os.getpgid(escapee) == escapee != first["command_pgid"]  # its own session
            cookies = [_cookie_of(first["command_pid"])] if on_linux else []
            if on_linux:
                assert _cookie_of(escapee) == cookies[0]  # outside the group, in the cookie
            groups.append(first["command_pgid"])
            os.kill(first["wrapper_pid"], signal.SIGKILL)
            if on_linux:  # found by the marker and KILLed, the escapee too
                await until(lambda: not alive(first["command_pid"]) and not alive(child))
                await until(lambda: group_gone(first["command_pgid"]))
                await until(lambda: not alive(escapee))
                await until(lambda: _cookie_carriers(cookies[0]) == [])
            await until(lambda: len(outcomes()) >= 1)
            await until(lambda: (second_spool / "spawn.json").exists())
            assert not loop.done()
            status = engine.oracle.store.job["j"].status
            second = read_json(second_spool / "spawn.json")
            await until(lambda: recorded("child", 2) is not None)
            await until(lambda: recorded("escapee", 2) is not None)
            escapee2 = recorded("escapee", 2)
            assert escapee2 is not None
            cookies += [_cookie_of(second["command_pid"])] if on_linux else []
            await engine.request_stop()
            await asyncio.wait_for(loop, settle_s)
            await until(lambda: group_gone(second["command_pgid"]))
            await until(lambda: not alive(second["command_pid"]))
            assert alive(escapee2)  # it left the group: no stop reaches it (DL-576)
            return first, second, status, cookies
        finally:
            if not loop.done():
                loop.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    pids: list[int] = []
    groups: list[int] = []
    try:
        first, second, status, cookies = asyncio.run(scenario())
        pids = [first["command_pid"], second["command_pid"]] if on_linux else []
    finally:
        for group in groups:  # off Linux the lost wrapper's command runs on
            with contextlib.suppress(OSError):
                os.killpg(group, signal.SIGKILL)
        # every pid either attempt recorded, on every platform and on a failure path too
        for path in tmp_path.glob("child.*"):
            with contextlib.suppress(OSError, ValueError, ProcessLookupError):
                os.kill(int(path.read_text()), signal.SIGKILL)
        for path in tmp_path.glob("escapee.*"):
            with contextlib.suppress(OSError, ValueError, ProcessLookupError):
                os.kill(int(path.read_text()), signal.SIGKILL)
    assert status == "RUNNING"
    stored = [record for _, record in read_records(run_root)]
    dispatches = [r.payload for r in stored if r.kind == "dispatch"]
    assert [d["ordinal"] for d in dispatches] == [1, 2]
    [outcome] = [
        r.payload
        for r in stored
        if r.kind == "outcome" and r.payload["attempt"] == dispatches[0]["attempt"]
    ]
    assert (outcome["outcome"], outcome["cause"]) == ("unobservable", "wrapper_lost")
    assert not (run_root / "runs" / "j.1" / "1" / "status.json").exists()
    [plan] = [
        r.payload
        for r in stored
        if r.kind == "follow_up"
        and r.payload["event"] == "plan"
        and r.payload["attempt"] == dispatches[0]["attempt"]
    ]
    assert plan["plan"] == "rerun"
    assert len(set(cookies)) == len(cookies)  # one cookie per attempt
    assert not any(alive(pid) for pid in pids)


def test_resume_refuses_catalog_drift(tmp_path: Path) -> None:
    """ss7 resume step 1: a changed estate re-baselines explicitly."""
    from datetime import datetime

    from runner_crash_driver import CRASH_JIL

    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import EngineError, VirtualClock
    from dsl41.runner_startup import start_run

    run_root = tmp_path / "run"
    catalog = lower_source(CRASH_JIL)
    changed = lower_source(CRASH_JIL.replace("sleep 120", "sleep 121"))
    assert catalog_hash(catalog) != catalog_hash(changed)

    async def scenario() -> str:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=datetime(2026, 7, 1, 8, 0)),
            adapters={"CMD": FakeAdapter()},
        )
        assert engine.journal is not None
        engine.journal.close()
        try:
            await resume_run(
                changed,
                run_root,
                clock=VirtualClock(start=datetime(2026, 7, 1, 8, 0)),
                adapters={"CMD": FakeAdapter()},
            )
        except EngineError as exc:
            return str(exc)
        return ""

    message = asyncio.run(scenario())
    assert "catalog hash mismatch" in message


def test_resume_refuses_clock_domain_flip(tmp_path: Path) -> None:
    from datetime import datetime

    from runner_crash_driver import CRASH_JIL

    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import EngineError, VirtualClock
    from dsl41.runner_startup import start_run

    catalog = lower_source(CRASH_JIL)
    run_root = tmp_path / "run"

    async def scenario() -> str:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=datetime(2026, 7, 1, 8, 0)),
            adapters={"CMD": FakeAdapter()},
        )
        assert engine.journal is not None
        engine.journal.close()
        try:
            await resume_run(
                catalog,
                run_root,
                clock=RealClock(),
                adapters={"CMD": LocalCommandAdapter()},
            )
        except EngineError as exc:
            return str(exc)
        return ""

    message = asyncio.run(scenario())
    assert "clock-domain mismatch" in message


# ------------------------- review-finding regressions (DL-44 amendments)

T0 = datetime(2026, 7, 1, 8, 0)

KILL_JIL = """\
insert_job: x
job_type: c
command: sleep 300
term_run_time: 1

insert_job: y
job_type: c
command: true
condition: s(x)
"""


def _fabricate_exit_record(run_root: Path, job: str, run_number: int, ended_at: datetime) -> None:
    """A late natural-exit record for the run the engine REALLY spawned --
    so it must carry that run's bound run_id, read from the journal's
    `dispatch` record, exactly as the real wrapper would have written it. A wrong id
    here is a different scenario: a stranger's record, which resume now
    REFUSES (DL-118 identity split) rather than consumes."""
    spawned = next(
        r["run_id"]
        for r in read_journal(run_root)
        if r.get("rec") == "dispatch" and (r["job"], r["run_number"]) == (job, run_number)
    )
    run_dir = run_root / "runs" / f"{job}.{run_number}" / "1"
    run_dir.mkdir(parents=True)
    (run_dir / "status.json").write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": spawned,
                "job": job,
                "run_number": run_number,
                "outcome": "exited",
                "exit_code": 0,
                "ended_at": ended_at.replace(tzinfo=UTC).isoformat(),  # aware
            }
        )
    )


def test_b1_advance_fired_kill_beats_late_exit_record_at_resume(tmp_path: Path) -> None:
    """The kill-wins gate, un-fired-timer half (DL-44 item 11b): the engine
    crashed BEFORE the term_run_time deadline ever fired, and the wrapper
    recorded a natural exit 0 (a SIGTERM-trapping command). At resume the
    replayed timer is still armed and due before the record's timestamp:
    the kill-wins gate must fire it first, drop the late exit record
    (journaled), and downstream s(x) must never run.

    Since S2 the drop is journaled as the REJECTION of an admitted attempt
    rather than as a `drop` record (concurrency-model ss4), and the time
    observation that let the deadline fire rides on that same attempt --
    which is the point of admitting the batch before deciding it. The
    attempt is in the log either way, so a replay of this journal reaches
    TERMINATED without needing the reconciliation to happen again."""
    from datetime import timedelta

    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import VirtualClock
    from dsl41.runner_startup import start_run

    catalog = lower_source(KILL_JIL)
    run_root = tmp_path / "run"

    async def scenario() -> tuple[dict[str, str], list[dict]]:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        from dsl41.oracle_state import Event

        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "x"}))
        await engine.run_until_quiescent(T0)  # x RUNNING; deadline armed, unfired
        assert engine.oracle.store.job["x"].status == "RUNNING"
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()  # "crash": nothing after the STARTJOB is journaled

        _fabricate_exit_record(run_root, "x", 1, T0 + timedelta(minutes=2))
        resumed = await resume_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await resumed.run_until_quiescent(T0 + timedelta(minutes=5))
        await resumed.shutdown()
        assert resumed.journal is not None
        resumed.journal.close()
        statuses: dict[str, str] = {job: rt.status for job, rt in resumed.oracle.store.job.items()}
        return statuses, read_journal(run_root)

    statuses, records = asyncio.run(scenario())
    assert statuses["x"] == "TERMINATED"  # the kill stands
    assert statuses["y"] == "INACTIVE"  # s(x) never satisfied
    rejected = [r for r in records if r.get("rec") == "decision" and r["decision"] == "rejected"]
    assert len(rejected) == 1  # loud, not silent
    late = next(r for r in records if r.get("seq") == rejected[0]["index"])
    assert late["payload"]["exit_code"] == 0 and late["source"] == "reconcile"
    # and the time observation that fired the kill is on that same attempt:
    # a replay of this journal reproduces TERMINATED from the log alone
    assert late["at"] == (T0 + timedelta(minutes=2)).isoformat()
    from dsl41.oracle import Oracle

    fresh = Oracle(lower_source(KILL_JIL))
    replay_inputs(fresh, records)
    assert fresh.store.job["x"].status == "TERMINATED"


class _AfterObservation(RuntimeError):
    """The wrapper report is durable and the ordinary feed is still owed."""


@pytest.mark.parametrize("interruptions", [0, 1, 2])
@pytest.mark.parametrize(
    ("limit", "owner"), [(1, "job"), (2, "job"), (30, "job"), (1, "box"), (30, "box")]
)
def test_a_recovered_exit_keeps_its_ordinary_time_order_across_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruptions: int, limit: int, owner: str
) -> None:
    from dsl41.oracle import Oracle
    from dsl41.runner_admission import Attempt, apply_attempt

    deadline = f"term_run_time: {limit}\n"
    job = "insert_job: x\njob_type: c\ncommand: x\n"
    box = "insert_job: parent\njob_type: b\n"
    source = (
        job + deadline
        if owner == "job"
        else box + deadline + "\n" + job + "box_name: parent\njob_terminator: 1\n"
    )
    catalog = lower_source(
        source
        + "\ninsert_job: y\njob_type: c\ncommand: y\ncondition: s(x)\n"
        + "\ninsert_job: z\njob_type: c\ncommand: z\ncondition: t(x)\nterm_run_time: 1\n"
    )
    root = tmp_path / "run"
    observed = T0 + timedelta(minutes=2)
    noon = T0 + timedelta(hours=4)

    async def run() -> None:
        engine = start_run(
            catalog, root, clock=VirtualClock(start=T0), adapters={"CMD": FakeAdapter(default=None)}
        )
        target = "x" if owner == "job" else "parent"
        try:
            engine.inject(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": target}))
            await engine.run_until_quiescent(T0)
        finally:
            await engine.shutdown()
            engine.journal.close()
        _fabricate_exit_record(root, "x", 1, observed)

        def cut_before_feeds(self: Engine) -> None:
            [_plan] = self.journal.open.plans.values()
            assert _plan.time_before_terminal == observed.isoformat()
            self.take_snapshot()
            raise _AfterObservation

        for _ in range(interruptions):
            engine = await resume_run(
                catalog,
                root,
                clock=VirtualClock(start=noon),
                adapters={"CMD": FakeAdapter(default=None)},
            )
            try:
                with monkeypatch.context() as scoped:
                    scoped.setattr(Engine, "perform_owed_plans", cut_before_feeds)
                    with pytest.raises(_AfterObservation):
                        await engine.run_until_quiescent(noon)
            finally:
                await engine.shutdown()
                engine.journal.close()

        engine = await resume_run(
            catalog,
            root,
            clock=VirtualClock(start=noon),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        try:
            await engine.run_until_quiescent(noon + timedelta(minutes=1))
            expected = "TERMINATED" if limit <= 2 else "SUCCESS"
            assert engine.oracle.store.job["x"].status == expected
            assert engine.oracle.store.job["y"].run_number == int(expected == "SUCCESS")
            if limit == 1:
                assert any(
                    item.job == "z"
                    and item.transition == "RUNNING->TERMINATED"
                    and item.at == observed
                    for item in engine.oracle.trace()
                )
        finally:
            await engine.shutdown()
            engine.journal.close()
        wire = read_journal(root)
        [feed] = [
            item
            for item in wire
            if item.get("source") == "reconcile" and item.get("payload", {}).get("job") == "x"
        ]
        assert feed["at"] == observed.isoformat()
        records = [record for _, record in read_records(root) if record.payload.get("job") == "x"]
        [plan] = [record.payload for record in records if record.kind == "follow_up"]
        [outcome] = [record.payload for record in records if record.kind == "outcome"]
        assert plan["time_before_terminal"] == observed.isoformat()
        assert outcome["outcome"] == "natural" and outcome["status"]["exit_code"] == 0
        assert datetime.fromisoformat(outcome["at"]) == noon
        replayed = Oracle(catalog)
        replay_inputs(replayed, wire)
        assert replayed.store.job["x"] == engine.oracle.store.job["x"]
        # A feed's admitted stamp can be later than the ordering instant it carries. Its
        # ordinary time half still sees each timer at the timer's own due instant.
        later = Oracle(catalog)
        later.feed(Event(at=T0, kind="FORCE_STARTJOB", payload={"job": target}))
        postponed = Attempt.model_validate(
            {key: value for key, value in feed.items() if key not in {"rec", "seq"}}
            | {"index": feed["seq"], "at": noon}
        )
        apply_attempt(later, postponed)
        assert later.store.job["x"].status == expected

    asyncio.run(run())


def test_equal_time_recovered_feeds_keep_durable_plan_order(tmp_path: Path, monkeypatch) -> None:
    catalog = lower_source(
        "insert_job: first\njob_type: c\ncommand: first\n"
        "\ninsert_job: next\njob_type: c\ncommand: next\n"
    )
    root = tmp_path / "run"
    observed = T0 + timedelta(minutes=2)
    jobs = ("first", "next")

    async def run():
        args = {"adapters": {"CMD": FakeAdapter(default=None)}}
        engine = start_run(catalog, root, clock=VirtualClock(start=T0), **args)
        for job in jobs:
            engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": job}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        engine.journal.close()
        for job in jobs:
            _fabricate_exit_record(root, job, 1, observed)

        append = Journal.append

        def after_first_observation(self, *records, **kwargs):
            result = append(self, *records, **kwargs)
            if any(
                record.kind == "outcome" and record.payload["job"] == "first" for record in records
            ):
                raise _AfterObservation
            return result

        engine = await resume_run(catalog, root, clock=VirtualClock(start=T0), **args)
        try:
            with monkeypatch.context() as scoped:
                scoped.setattr(Journal, "append", after_first_observation)
                with pytest.raises(_AfterObservation):
                    await engine.run_until_quiescent(observed)
        finally:
            await engine.shutdown()
            engine.journal.close()
        assert [
            record.payload["job"] for _, record in read_records(root) if record.kind == "outcome"
        ] == ["first"]
        engine = await resume_run(catalog, root, clock=VirtualClock(start=observed), **args)
        try:
            await engine.run_until_quiescent(observed + timedelta(minutes=1))
            assert [engine.oracle.store.job[job].status for job in jobs] == ["SUCCESS", "SUCCESS"]
        finally:
            await engine.shutdown()
            engine.journal.close()
        assert [
            (item["at"], item["payload"]["job"])
            for item in read_journal(root)
            if item.get("source") == "reconcile"
        ] == [(observed.isoformat(), job) for job in jobs]

    asyncio.run(run())


def test_b1_advance_record_replays_the_kill(tmp_path: Path) -> None:
    """The kill-wins gate, fired-timer half (DL-44 item 11a): the engine fired
    the deadline live (advance journaled WAL-first), then crashed. Replay
    alone must reproduce TERMINATED, and the stale spool record is skipped
    without any reconcile injection."""
    from datetime import timedelta

    from dsl41.oracle import Oracle
    from dsl41.oracle_state import Event
    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import VirtualClock
    from dsl41.runner_journal import replay_inputs
    from dsl41.runner_startup import start_run

    catalog = lower_source(KILL_JIL)
    run_root = tmp_path / "run"

    async def scenario() -> tuple[dict[str, str], list[dict]]:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "x"}))
        await engine.run_until_quiescent(T0 + timedelta(minutes=2))  # deadline fires
        assert engine.oracle.store.job["x"].status == "TERMINATED"
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

        _fabricate_exit_record(run_root, "x", 1, T0 + timedelta(minutes=2))
        resumed = await resume_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        await resumed.run_until_quiescent(T0 + timedelta(minutes=5))
        await resumed.shutdown()
        assert resumed.journal is not None
        resumed.journal.close()
        statuses: dict[str, str] = {job: rt.status for job, rt in resumed.oracle.store.job.items()}
        return statuses, read_journal(run_root)

    statuses, records = asyncio.run(scenario())
    assert statuses["x"] == "TERMINATED" and statuses["y"] == "INACTIVE"
    # the spool record was superseded by replayed truth: no reconcile input
    assert not [r for r in records if r.get("rec") == "input" and r.get("source") == "reconcile"]
    # and replay alone (journal render's path) reproduces the kill
    oracle = Oracle(lower_source(KILL_JIL))
    replay_inputs(oracle, records)
    assert oracle.store.job["x"].status == "TERMINATED"


def test_b1_gate_sees_due_kill_before_forged_completion() -> None:
    """The kill-wins gate, live and white-box: a completion stamped after a due
    term_run_time deadline must lose to it -- the gate advances the oracle
    to the completion's instant first and then drops it as terminal."""
    from datetime import timedelta

    from dsl41.oracle_state import Event
    from dsl41.runner import Engine
    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_clock import VirtualClock

    async def scenario() -> None:
        engine = Engine(
            lower_source(KILL_JIL),
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "x"}))
        await engine.run_until_quiescent(T0)  # deadline armed, unfired
        engine._enqueue(
            Event(
                at=T0 + timedelta(minutes=2),
                kind="STATUS",
                payload={"job": "x", "run_number": 1, "exit_code": 0},
            ),
            source="adapter",  # what makes it a COMPLETION, and so gated
        )
        await engine.run_until_quiescent(T0 + timedelta(minutes=2))
        assert engine.oracle.store.job["x"].status == "TERMINATED"  # kill wins
        assert engine.drops and "already terminal" in engine.drops[0][1]
        await engine.shutdown()

    asyncio.run(scenario())


def test_m3_malformed_status_records_map_truthfully() -> None:
    """status.json is the sole outcome channel (ss6a), so a lying or
    truncated record can only make things worse, never better -- and the
    cause must say what was actually wrong."""
    from dsl41.runner_adapters import outcome_from_status

    malformed_exit = outcome_from_status({"outcome": "exited"})
    assert isinstance(malformed_exit, Failed) and "malformed" in malformed_exit.cause
    stringly = outcome_from_status({"outcome": "exited", "exit_code": "7"})
    assert isinstance(stringly, Failed) and "'7'" in stringly.cause
    unsigned = outcome_from_status({"outcome": "signaled"})
    assert unsigned == Terminated("killed by signal (unrecorded)")
    unknown = outcome_from_status({"outcome": "gremlins"})
    assert isinstance(unknown, Failed) and "unrecognized" in unknown.cause
    # the wrapper's own verdict on a kill it observed, its cause kept or defaulted
    assert outcome_from_status({"outcome": "terminated", "cause": "parent lost"}) == Terminated(
        "parent lost"
    )
    assert outcome_from_status({"outcome": "terminated"}) == Terminated("terminated")
    # the fourth outcome: the wrapper could not start the command
    assert outcome_from_status({"outcome": "spawn_failed", "error": "no such file"}) == Failed(
        "spawn failed: no such file"
    )
    # a corrupt record's outcome need not be a STRING: `load_json` admits
    # nested JSON, so a list or a dict reaches this function and must still
    # degrade to a truthful FAILURE rather than crash the reader
    for corrupt in ([], {"a": 1}, ["exited"], 7, None):
        refused = outcome_from_status({"outcome": corrupt})
        assert isinstance(refused, Failed), corrupt
        assert "unrecognized" in refused.cause, corrupt


def test_m4_resume_refuses_incomplete_fw_without_adapter(tmp_path: Path) -> None:
    """An incomplete FW run whose re-dispatch adapter is missing at resume
    refuses loudly: a watch nothing can re-drive would otherwise hang
    RUNNING for the life of the estate."""
    from dsl41.oracle_state import Event
    from dsl41.runner_adapters import FakeAdapter, FileWatcherAdapter
    from dsl41.runner_clock import EngineError, VirtualClock
    from dsl41.runner_startup import start_run

    fw_jil = "insert_job: w\njob_type: f\nwatch_file: /nonexistent/watched\n"
    catalog = lower_source(fw_jil)
    run_root = tmp_path / "run"

    async def scenario() -> str:
        engine = start_run(
            catalog,
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"FW": FileWatcherAdapter()},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "w"}))
        await engine.run_until_quiescent(T0)  # watcher parked mid-poll
        assert engine.oracle.store.job["w"].status == "RUNNING"
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        try:
            await resume_run(
                catalog,
                run_root,
                clock=VirtualClock(start=T0),
                adapters={"CMD": FakeAdapter()},  # FW adapter forgotten
            )
        except EngineError as exc:
            return str(exc)
        return ""

    message = asyncio.run(scenario())
    # since DL-130 the pinned root refuses one gate earlier, before replay,
    # naming the missing type -- the same loud refusal, moved to where
    # nothing has mutated yet
    assert "no adapter" in message and "FW" in message


def test_m6_wrapper_spawn_failure_fails_job_not_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An EMFILE-class glitch spawning the WRAPPER fails that one job with
    a truthful FAILURE cause -- nothing started, so the engine can say so.
    The loop survives and other jobs complete normally."""
    from dsl41.oracle_state import Event
    from dsl41.runner_startup import start_run

    jil = (
        "insert_job: doomed\njob_type: c\ncommand: true\n\n"
        "insert_job: fine\njob_type: c\ncommand: true\n"
    )
    catalog = lower_source(jil)
    real_spawn = asyncio.create_subprocess_exec

    async def flaky_spawn(*args: object, **kwargs: object):
        if any("runner_wrapper" in str(a) for a in args) and flaky_spawn.fail:  # type: ignore[attr-defined]
            flaky_spawn.fail = False  # type: ignore[attr-defined]
            raise OSError(24, "Too many open files")
        return await real_spawn(*args, **kwargs)  # type: ignore[arg-type]

    flaky_spawn.fail = True  # type: ignore[attr-defined]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", flaky_spawn)

    async def scenario() -> tuple[dict[str, str], list[dict]]:
        clock = RealClock()
        engine = start_run(
            catalog,
            tmp_path / "run",
            clock=clock,
            adapters={"CMD": LocalCommandAdapter(grace_seconds=2.0)},
        )
        # sequential so the single flaky spawn deterministically hits doomed
        engine.inject(Event(at=clock.now(), kind="STARTJOB", payload={"job": "doomed"}))
        await engine.run_until_quiescent(datetime.max)
        engine.inject(Event(at=clock.now(), kind="STARTJOB", payload={"job": "fine"}))
        await engine.run_until_quiescent(datetime.max)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        statuses: dict[str, str] = {job: rt.status for job, rt in engine.oracle.store.job.items()}
        return statuses, read_journal(tmp_path / "run")

    statuses, records = asyncio.run(scenario())
    assert statuses == {"doomed": "FAILURE", "fine": "SUCCESS"}
    causes = [
        r["payload"].get("cause")
        for r in records
        if r.get("rec") == "input" and r["payload"].get("job") == "doomed"
    ]
    # the attempt's spawn_failed feeds FAILURE `wrapper_spawn_failed` (DL-426); the outcome keeps
    # the error text as evidence
    assert "wrapper_spawn_failed" in causes
    [ended] = [
        r.payload
        for _, r in read_records(tmp_path / "run")
        if r.kind == "outcome" and r.payload["job"] == "doomed"
    ]
    assert ended["outcome"] == "spawn_failed"
    assert "wrapper spawn failed" in ended["status"]["error"]


def test_enospc_on_the_runs_dir_fails_loudly_and_resolves_at_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ss13 item 3's ENOSPC case: the runs dir is full when the adapter
    creates `runs/<job>.<run_number>/`.

    An unspawnable WRAPPER fails one job and the loop lives on
    (test_m6_wrapper_spawn_failure_fails_job_not_engine): nothing started,
    so the engine can say so truthfully. A runs dir that cannot be written
    is the other case -- the SPAWN effect is already applied and durable,
    and the directory that would have carried the answer does not exist --
    so the engine raises instead of deciding. Nothing invents a completion:
    the store holds the dispatch and no outcome, and the restart settles the
    attempt from the absent spool: no record and no command is unobservable,
    so the interruption rule runs the idempotent job again as attempt 2 of
    the same run (DL-424)."""
    import errno

    from dsl41.oracle_state import Event
    from dsl41.runner_startup import start_run

    jil = (
        "insert_job: doomed\njob_type: c\ncommand: true\n\n"
        "insert_job: fine\njob_type: c\ncommand: true\n"
    )
    catalog = lower_source(jil)
    run_root = tmp_path / "run"
    real_mkdir = Path.mkdir
    full = {"disk": True}

    def no_space(self: Path, *args: object, **kwargs: object) -> None:
        if full["disk"] and self.name.startswith("doomed."):
            full["disk"] = False  # the retry at resume finds room again
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", no_space)

    async def crash() -> None:
        clock = RealClock()
        engine = start_run(
            catalog,
            run_root,
            clock=clock,
            adapters={"CMD": LocalCommandAdapter(grace_seconds=2.0)},
        )
        engine.inject(Event(at=clock.now(), kind="STARTJOB", payload={"job": "doomed"}))
        with pytest.raises(OSError) as full_disk:
            await engine.run_until_quiescent(datetime.max)
        assert full_disk.value.errno == errno.ENOSPC
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()

    asyncio.run(crash())
    records = read_journal(run_root)
    assert [r["rec"] for r in records].count("decision") == 1  # the SPAWN was applied
    # ...and nothing spoke for the run: no completion, no run directory
    assert [r for r in records if r.get("rec") == "input" and r.get("source") == "adapter"] == []
    assert list((run_root / "runs").iterdir()) == []

    async def resume() -> dict[str, str]:
        engine = await resume_run(
            catalog,
            run_root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=2.0)},
            grace_seconds=2.0,
        )
        await engine.run_until_quiescent(datetime.max)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return {job: rt.status for job, rt in engine.oracle.store.job.items()}

    assert asyncio.run(resume())["doomed"] == "SUCCESS"
    from dsl41.runner_journal import read_records

    stored = [r.payload for _, r in read_records(run_root) if r.payload.get("job") == "doomed"]
    [lost] = [p for p in stored if p.get("outcome") == "unobservable"]
    # no spool, no record, no command: the attempt chart's wrapper_gone, with no record to keep
    first = next(p for p in stored if p.get("ordinal") == 1)
    assert (lost["attempt"], lost["status"]) == (first["attempt"], {})
    assert [p["ordinal"] for p in stored if "ordinal" in p] == [1, 2]
    assert (run_root / "runs" / "doomed.1" / "2" / "status.json").exists()


@contextlib.contextmanager
def full_disk(run_dir: Path):
    """A run dir nothing can be written into -- an ENOSPC stand-in that a
    test can turn on at a chosen instant. Restored on the way out, or the
    temp tree cannot be removed."""
    os.chmod(run_dir, 0o500)
    try:
        yield
    finally:
        os.chmod(run_dir, 0o700)


def _at_pause(proc: subprocess.Popen) -> None:
    """Wait until the wrapper has SIGSTOPped itself at its pause point --
    the instant a test may change the world under it."""
    wait_for(lambda: proc_state(proc.pid) == "T")


def _continue_and_wait(proc: subprocess.Popen) -> int:
    """Release a wrapper stopped at a pause point and collect its exit."""
    os.kill(proc.pid, signal.SIGCONT)
    return proc.wait(timeout=30)


def test_rc3_a_spawn_that_cannot_be_recorded_kills_what_it_started(tmp_path: Path) -> None:
    """ss6a rc 3, the spawn.json half (DL-43 item 4): the command is running
    and its identity cannot be made durable. Running unrecorded is refused
    -- the wrapper kills what it started, tries the status record anyway,
    and exits 3. Here the status write fails too, so the run leaves no
    record at all, which the restart reads as unobservable, never an
    outcome."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    proc, lifeline_w = spawn_wrapper(
        run_dir, "sleep 120", pause="post_spawn_pre_record", grace_seconds=0.5
    )
    try:
        _at_pause(proc)  # the command is up; the disk fills before the record
        with full_disk(run_dir):
            assert _continue_and_wait(proc) == 3
        assert (run_dir / "out.log").exists()  # the command DID spawn
        assert not (run_dir / "spawn.json").exists()
        assert not (run_dir / "status.json").exists()
    finally:
        os.close(lifeline_w)
    # no record at all: the restart's attempt chart reads it as unobservable (DL-426)


def test_rc3_a_status_that_cannot_be_written_never_reports_an_outcome(tmp_path: Path) -> None:
    """ss6a rc 3, the status.json half: the exit was OBSERVED and the record
    failed. status.json is the sole data channel, so the exit code dies with
    the wrapper -- rc 3 is a notification, not an answer, and the restart
    reads unobservable instead of the code the wrapper saw."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    proc, lifeline_w = spawn_wrapper(run_dir, "exit 5", pause="post_record", grace_seconds=0.5)
    try:
        wait_for(lambda: (run_dir / "spawn.json").exists())
        _at_pause(proc)
        with full_disk(run_dir):
            assert _continue_and_wait(proc) == 3
        assert not (run_dir / "status.json").exists()
    finally:
        os.close(lifeline_w)
    assert (run_dir / "spawn.json").exists()  # observed, then unrecorded: no exit code to read


def test_rc3_a_full_disk_at_spawn_leaves_no_record_and_exits_three(tmp_path: Path) -> None:
    """ss6a rc 3, the both-failed half: /bin/sh is unspawnable (the log
    files cannot be created) AND the `spawn_failed` record cannot be
    written. The wrapper exits 3 loudly on stderr rather than exiting 0
    over a run nobody can hear about."""
    run_dir = tmp_path / "j1.1"
    run_dir.mkdir()
    with full_disk(run_dir):
        proc, lifeline_w = spawn_wrapper(run_dir, "true", grace_seconds=0.5)
        try:
            assert proc.wait(timeout=30) == 3
        finally:
            os.close(lifeline_w)
        assert not (run_dir / "out.log").exists()  # nothing ever started
        assert not (run_dir / "status.json").exists()
