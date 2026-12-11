"""`dsl41 run` on a run root (cli_run._serve_run): a root that holds `engine.db` resumes
whether or not `--resume` is given, so a supervisor rerunning the same command line restarts
the engine; `--resume` is an accepted no-op; a missing root is created and starts a new run."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from genesis_harness import C1_JIL, _catalog
from lifecycle_lines import without_lifecycle
from typer.testing import CliRunner

from dsl41 import runner_startup
from dsl41.cli import app
from dsl41.cli_run import _serve_run
from dsl41.runner_clock import EngineError, RealClock
from dsl41.runner_config import RuntimeProfile


def _serve_until_built(
    run_root: Path, resume: bool, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, list[str]]:
    """Run `_serve_run` up to the engine it builds; answer the exit code and which path it
    took. The built engine is closed and the run refused, so nothing serves."""
    taken: list[str] = []
    real_start, real_resume = runner_startup.start_run, runner_startup.resume_run

    def start(*args: Any, **kwargs: Any) -> Any:
        taken.append("start")
        engine = real_start(*args, **kwargs)
        engine.journal.close()
        raise EngineError("test: stop once genesis is done")

    async def resume(*args: Any, **kwargs: Any) -> Any:
        taken.append("resume")
        engine = await real_resume(*args, **kwargs)
        await engine.shutdown()
        engine.journal.close()
        raise EngineError("test: stop once the restart is done")

    monkeypatch.setattr(runner_startup, "start_run", start)
    monkeypatch.setattr(runner_startup, "resume_run", resume)
    catalog, _ = _catalog(C1_JIL)
    code = asyncio.run(_serve_run(catalog, run_root, resume, [], profile=RuntimeProfile()))
    return code, taken


def test_an_existing_root_resumes_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run"
    assert _serve_until_built(run_root, False, monkeypatch)[1] == ["start"]  # the first run
    code, taken = _serve_until_built(run_root, False, monkeypatch)
    assert (code, taken) == (2, ["resume"])


def test_the_resume_flag_is_still_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_root = tmp_path / "run"
    assert _serve_until_built(run_root, False, monkeypatch)[1] == ["start"]  # the first run
    capsys.readouterr()
    code, taken = _serve_until_built(run_root, True, monkeypatch)
    assert (code, taken) == (2, ["resume"])
    assert "stop once the restart is done" in capsys.readouterr().err
    fresh = tmp_path / "fresh"  # the flag on a root with no store starts a new run
    assert _serve_until_built(fresh, True, monkeypatch)[1] == ["start"]


def test_a_missing_root_is_created_and_starts_a_new_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "not" / "yet"
    code, taken = _serve_until_built(run_root, False, monkeypatch)
    assert (code, taken) == (2, ["start"])
    assert (run_root / "engine.db").exists()


def test_a_refused_root_gains_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """spec-wiring 1b: `engine.toml` is written only once the root's refusals have passed. A 1.x
    root and a store of another state version are refused, and neither gains the file."""
    import sqlite3
    from contextlib import closing

    catalog, _ = _catalog(C1_JIL)
    old = tmp_path / "old"
    old.mkdir()
    (old / "journal.jsonl").write_text("")
    code = asyncio.run(_serve_run(catalog, old, False, [], profile=RuntimeProfile()))
    assert code == 2
    # DL-445: legacy witnesses refuse before creating a lock file.
    assert sorted(path.name for path in old.iterdir()) == ["journal.jsonl"]

    run_root = tmp_path / "run"
    assert _serve_until_built(run_root, False, monkeypatch)[1] == ["start"]
    assert not (run_root / "engine.toml").exists()  # the stand-in refusal came after genesis
    with closing(sqlite3.connect(run_root / "engine.db", isolation_level=None)) as db:
        db.execute("UPDATE meta SET value = '999' WHERE key = 'state_version'")
    monkeypatch.undo()
    code = asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile()))
    assert code == 2
    assert not (run_root / "engine.toml").exists()


def _engine_records(run_root: Path) -> list[str]:
    from store_surgery import rows

    return [body["event"] for _, kind, body in rows(run_root) if kind == "engine"]


def test_an_engine_that_never_reaches_running_records_shutdown_during_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spec-wiring 1b: an engine stopped before it reached RUNNING records
    `shutdown_during_startup` and takes no snapshot; one that reached it records its shutdown
    and snapshots."""
    import sqlite3
    from contextlib import closing

    from dsl41 import cli_run

    from dsl41.runner_control import ControlServer

    async def bind_fails(self: ControlServer) -> None:
        raise EngineError("test: the bind fails")

    async def stopped_while_recovering(engine: Any, loop_task: Any) -> bool:
        # SIGTERM during a restart's recovery: STARTING + stop_requested (spec-drain)
        engine.request_stop()
        await asyncio.wait({loop_task})
        return False

    catalog, _ = _catalog(C1_JIL)
    run_root = tmp_path / "run"
    with monkeypatch.context() as patched:
        patched.setattr(ControlServer, "start", bind_fails)
        assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 2

    async def bound(self: ControlServer) -> None:
        return None  # the socket is not under test here

    monkeypatch.setattr(ControlServer, "start", bound)
    monkeypatch.setattr(cli_run, "_await_started", stopped_while_recovering)
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    # the restart never recorded `engine started`: the stop came before its recovery ended
    assert _engine_records(run_root) == [
        "started",
        "shutdown_during_startup",
        "shutdown_during_startup",
    ]
    with closing(sqlite3.connect(run_root / "engine.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone() == (0,)
    assert (run_root / "engine.toml").exists()  # the refusals had passed


def test_the_socket_is_bound_before_the_restart_s_catch_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spec-restart §8, ruling R2: genesis binds after its `engine started`; a restart binds
    before its loop takes the first catch-up step, so before `engine started`. A bind that
    fails leaves an engine that never reached RUNNING: `shutdown_during_startup`, no
    snapshot."""
    from dsl41.runner_control import ControlServer

    seen: list[list[str]] = []

    async def start(self: ControlServer) -> None:
        seen.append(_engine_records(run_root))
        raise EngineError("test: the bind fails")

    catalog, _ = _catalog(C1_JIL)
    run_root = tmp_path / "run"
    monkeypatch.setattr(ControlServer, "start", start)
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 2
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 2
    # genesis bound once `engine started` was durable; the restart before its own
    assert seen == [["started"], ["started", "shutdown_during_startup"]]
    assert _engine_records(run_root)[-1] == "shutdown_during_startup", _engine_records(run_root)


def _stop_once_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the engine as SIGTERM does once `run` has seen it started: after a restart's
    catch-up, with the control socket bound."""
    from dsl41 import cli_run

    real = cli_run._await_started

    async def await_started(engine: Any, loop_task: Any) -> bool:
        started = await real(engine, loop_task)
        if started:
            asyncio.get_running_loop().call_soon(engine.request_stop)
        return started

    monkeypatch.setattr(cli_run, "_await_started", await_started)


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize("changed", [False, True])
def test_main_config_restart_reports_only_positive_pending_count(short_root, monkeypatch, changed):
    at = datetime(2026, 7, 1, 9)
    monkeypatch.setattr(RealClock, "now", lambda self: at)
    estate = short_root / "estate.jil"
    estate.write_text("insert_job: utility\njob_type: c\ncommand: true\nmachine: localhost\n")
    config = short_root / "dsl41.toml"
    config.write_text(
        f'format_version = 1\n[engine]\nrun_root = "{short_root}/run"\n'
        '[estate]\ninclude = ["estate.jil"]\n[lint]\nignore = ["L011"]\n'
    )
    _stop_once_serving(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(app, ["run", "--config", str(config)])
    assert first.exit_code == 0, first.output
    if changed:
        estate.write_text(estate.read_text() + "description: pending\n")
    resumed = runner.invoke(app, ["run", "--config", str(config)])
    assert resumed.exit_code == 0, resumed.output
    pending = [line for line in resumed.stderr.splitlines() if "pending source changes" in line]
    assert pending == (
        [f"1 pending source changes; run dsl41 reread -S {short_root}/run/control.sock"]
        if changed
        else []
    )


@pytest.mark.usefixtures("cli_env")
def test_main_config_start_logs_its_root_and_a_new_run_then_a_restart(short_root, monkeypatch):
    """The first line names the configured root before it is read; the running line says
    whether the store was new, once per start (DL-602)."""
    from dsl41.ir import tool_version

    estate = short_root / "estate.jil"
    estate.write_text("insert_job: utility\njob_type: c\ncommand: true\nmachine: localhost\n")
    config = short_root / "dsl41.toml"
    config.write_text(
        f'format_version = 1\n[engine]\nrun_root = "{short_root}/run"\n'
        '[estate]\ninclude = ["estate.jil"]\n[lint]\nignore = ["L011"]\n'
    )
    _stop_once_serving(monkeypatch)
    starting = f"dsl41: engine starting: version {tool_version()}, run root {short_root}/run"
    for how in ("new run", "restart"):
        result = CliRunner().invoke(app, ["run", "--config", str(config)])
        assert result.exit_code == 0, result.output
        lines = result.stderr.splitlines()
        assert lines.count(starting) == 1 and lines[0] == starting
        running = [line for line in lines if line.startswith("dsl41: engine running: ")]
        assert running == [f"dsl41: engine running: state 30, catalog revision 1, 1 jobs, {how}"]


def _one_job_config(short_root: Path, engine: str = "") -> Path:
    (short_root / "estate.jil").write_text(
        "insert_job: utility\njob_type: c\ncommand: true\nmachine: localhost\n"
    )
    config = short_root / "dsl41.toml"
    config.write_text(
        f'format_version = 1\n[engine]\nrun_root = "{short_root}/run"\n{engine}'
        '[estate]\ninclude = ["estate.jil"]\n[lint]\nignore = ["L011"]\n'
    )
    return config


@pytest.mark.usefixtures("cli_env")
def test_main_config_refusal_of_a_host_setting_follows_the_first_line(short_root):
    """The first line is written where the configured root is first known, so a refusal of a
    host setting read after it has the line above it (DL-602)."""
    from dsl41.ir import tool_version

    config = _one_job_config(short_root, f'expired_dir = "{short_root}/run/expired"\n')
    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 2, result.output
    lines = result.stderr.splitlines()
    assert (
        lines[0] == f"dsl41: engine starting: version {tool_version()}, run root {short_root}/run"
    )
    assert "expired_dir must lie outside engine.run_root" in "\n".join(lines[1:])


@pytest.mark.usefixtures("cli_env")
def test_a_version_lookup_that_raises_drops_the_first_line_and_keeps_the_run(
    short_root, monkeypatch
):
    """A line that cannot be made is dropped: the run starts, serves and stops as it does,
    with its exit code (DL-602)."""
    import sys

    from dsl41 import ir

    real = ir.tool_version

    def raising() -> str:
        if sys._getframe(1).f_code.co_name == "_say_starting":
            raise RuntimeError("test: the version lookup fails")
        return real()

    monkeypatch.setattr(ir, "tool_version", raising)
    config = _one_job_config(short_root)
    _stop_once_serving(monkeypatch)
    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    lines = result.stderr.splitlines()
    assert not [line for line in lines if line.startswith("dsl41: engine starting: ")]
    assert [line for line in lines if line.startswith("dsl41: engine running: ")] == [
        "dsl41: engine running: state 30, catalog revision 1, 1 jobs, new run"
    ]
    assert result.stdout.splitlines()[-1] == "engine stopped: clean_shutdown"


@pytest.mark.usefixtures("cli_env")
def test_main_config_restart_logs_a_slow_pending_source_scan(short_root, monkeypatch, slow_reads):
    """DL-572: the restart's scan of the estate files for changes runs on the engine's loop,
    so a slow one is logged."""
    at = datetime(2026, 7, 1, 9)
    monkeypatch.setattr(RealClock, "now", lambda self: at)
    estate = short_root / "estate.jil"
    estate.write_text("insert_job: utility\njob_type: c\ncommand: true\nmachine: localhost\n")
    config = short_root / "dsl41.toml"
    config.write_text(
        f'format_version = 1\n[engine]\nrun_root = "{short_root}/run"\n'
        '[estate]\ninclude = ["estate.jil"]\n[lint]\nignore = ["L011"]\n'
    )
    _stop_once_serving(monkeypatch)
    runner = CliRunner()
    assert runner.invoke(app, ["run", "--config", str(config)]).exit_code == 0
    resumed = runner.invoke(app, ["run", "--config", str(config)])
    assert resumed.exit_code == 0, resumed.output
    assert (
        "dsl41: WARNING: slow: scanning the estate files for changes since the start"
        " took 10.0 s (over 3 s)"
    ) in resumed.stderr.splitlines()


@pytest.mark.usefixtures("cli_env", "local_timezone")
def test_run_reports_missed_starts_on_stderr(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import pwd

    account = pwd.getpwuid(os.geteuid())
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: pwd.struct_passwd((*account[:6], "/bin/sh")))
    text = (
        "insert_job: daily\njob_type: c\ncommand: x\nmachine: localhost\n"
        'date_conditions: 1\ndays_of_week: all\nstart_times: "10:00"\n'
    )
    estate = short_root / "estate.jil"
    estate.write_text(text)
    catalog, _ = _catalog(text, name=str(estate))
    at = datetime(2026, 7, 1, 9)
    monkeypatch.setattr(RealClock, "now", lambda self: at)
    profile = RuntimeProfile()
    wiring = runner_startup.wire_from_profile(profile)
    run_root = short_root / "run"
    genesis = runner_startup.start_run(
        catalog,
        run_root,
        clock=RealClock(),
        adapters=wiring.adapters,
        enable_schedules=True,
        launched=profile,
    )
    assert genesis.journal is not None
    genesis.journal.close()
    at = datetime(2026, 7, 1, 10, 5)
    _stop_once_serving(monkeypatch)
    result = CliRunner().invoke(app, ["run", str(estate), "--run-root", str(run_root)])
    assert result.exit_code == 0, result.output
    assert without_lifecycle(result.stderr) == (
        "engine was down 2026-07-01T11:00:00 to 2026-07-01T12:05:00; "
        "1 scheduled start was missed and will not run late\n"
        "  daily: 1 missed, last 2026-07-01T12:00:00\n"
    )


def test_a_crash_while_draining_leaves_the_drain_for_the_restart(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opus 4: only the lifecycle's STOPPED writes a shutdown record. An exception while the
    engine drains exits 1 and writes none, so the restart's fold sees the drain and records
    `drain_interrupted` before it starts."""
    from dsl41.runner import Engine

    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    _stop_once_serving(monkeypatch)
    real = Engine.journal_lifecycle

    def crash(self: Engine, event: str) -> None:
        real(self, event)
        raise RuntimeError("test: the engine dies while it drains")

    with monkeypatch.context() as patched:
        patched.setattr(Engine, "journal_lifecycle", crash)
        assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 1
    assert _engine_records(run_root) == ["started", "draining"]
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    assert _engine_records(run_root) == [
        "started",
        "draining",
        "drain_interrupted",
        "started",
        "draining",
        "clean_shutdown",
        "snapshot",
    ]


def test_a_shutdown_record_that_cannot_be_written_exits_one(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Astra M4: a drain whose shutdown snapshot fails is no clean stop: exit 1, the error on
    stderr. The record came first, so the restart reads a finished drain."""
    from dsl41.runner import Engine

    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    _stop_once_serving(monkeypatch)

    def no_space(self: Engine) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Engine, "take_snapshot", no_space)
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 1
    assert "No space left on device" in capsys.readouterr().err
    assert _engine_records(run_root) == ["started", "draining", "clean_shutdown"]


def test_a_stop_while_the_engine_is_built_reaches_the_lifecycle(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra M2: every SIGTERM is `stop_requested`. One that lands while a restart is built
    (the fold) is kept and handed to the engine once it exists: STARTING +
    stop_requested records `shutdown_during_startup` and exits 0."""
    import signal

    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    _stop_once_serving(monkeypatch)
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    real = runner_startup.resume_run

    async def signalled(*args: Any, **kwargs: Any) -> Any:
        signal.raise_signal(signal.SIGTERM)  # handled by the run's early handler
        await asyncio.sleep(0.1)  # the loop delivers it while the restart is built
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner_startup, "resume_run", signalled)
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    assert _engine_records(run_root)[-1] == "shutdown_during_startup", _engine_records(run_root)


def _spy_on_stall_watchdogs(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The loop-stall watchdogs `run` starts (DL-574), real ones, in the order started."""
    from dsl41 import cli_run

    started: list[Any] = []
    real = cli_run.start_loop_stall_watchdog

    def spy(loop: Any) -> Any:
        started.append(real(loop))
        return started[-1]

    monkeypatch.setattr(cli_run, "start_loop_stall_watchdog", spy)
    return started


def test_run_starts_the_loop_stall_watchdog_and_a_clean_stop_cancels_it(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-574: started once the engine's loop task runs; the shutdown path cancels it."""
    started = _spy_on_stall_watchdogs(monkeypatch)
    _stop_once_serving(monkeypatch)
    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    assert len(started) == 1
    assert started[0]._handle.cancelled()


def test_an_engine_failure_cancels_the_loop_stall_watchdog(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsl41.runner import Engine

    started = _spy_on_stall_watchdogs(monkeypatch)
    _stop_once_serving(monkeypatch)

    def no_space(self: Engine) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Engine, "take_snapshot", no_space)
    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 1
    assert len(started) == 1
    assert started[0]._handle.cancelled()


def test_a_run_that_never_started_serving_cancels_the_loop_stall_watchdog(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsl41 import cli_run
    from dsl41.runner_control import ControlServer

    async def bound(self: ControlServer) -> None:
        return None

    async def stopped_while_recovering(engine: Any, loop_task: Any) -> bool:
        engine.request_stop()
        await asyncio.wait({loop_task})
        return False

    started = _spy_on_stall_watchdogs(monkeypatch)
    monkeypatch.setattr(ControlServer, "start", bound)
    monkeypatch.setattr(cli_run, "_await_started", stopped_while_recovering)
    catalog, _ = _catalog(C1_JIL)
    run_root = short_root / "run"
    assert asyncio.run(_serve_run(catalog, run_root, False, [], profile=RuntimeProfile())) == 0
    assert len(started) == 1
    assert started[0]._handle.cancelled()


def test_a_bind_that_fails_starts_no_loop_stall_watchdog(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsl41.runner_control import ControlServer

    async def bind_fails(self: ControlServer) -> None:
        raise EngineError("test: the bind fails")

    started = _spy_on_stall_watchdogs(monkeypatch)
    monkeypatch.setattr(ControlServer, "start", bind_fails)
    catalog, _ = _catalog(C1_JIL)
    assert (
        asyncio.run(_serve_run(catalog, short_root / "run", False, [], profile=RuntimeProfile()))
        == 2
    )
    assert started == []


def test_rehearse_starts_no_loop_stall_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dsl41 import cli_run, time_watchdog

    armed: list[object] = []
    for module in (cli_run, time_watchdog):
        monkeypatch.setattr(
            module, "start_loop_stall_watchdog", lambda *args, **kwargs: armed.append(args)
        )
    jil = tmp_path / "estate.jil"
    jil.write_text(C1_JIL)
    result = CliRunner().invoke(app, ["rehearse", str(jil)])
    assert result.exit_code == 0, result.output
    assert armed == []
