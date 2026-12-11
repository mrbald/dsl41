"""The runner verbs (DL-137): execute an estate, rehearse one, read one back.

`run` and `rehearse` drive the engine through the same `start_run`/`resume_run` path: `run` on
the wall clock with real processes, `rehearse` on the virtual clock with scripted adapters.
`journal` and `runs` are their offline readers: a run root's store replayed through a fresh
oracle, and run history folded out of one or more run roots.
"""

from __future__ import annotations

import contextlib
import shlex
import sys

from enum import Enum
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import typer

from dsl41.ast_jil import JilFile
from dsl41.cli_common import (
    ENVIRONMENT_OPT,
    ESTATE_FILES,
    MANIFEST_OPT,
    PERMIT_UNKNOWN,
    PROPERTIES,
    SEMANTICS_OPT,
    TIMEZONE_MAP_OPT,
    TIMEZONE_OPT,
    check_base_tz,
    estate_args,
    import_tui_or_exit_2,
    load_catalog_and_ast_or_exit_2,
    load_catalog_or_exit_2,
    load_semantics,
    load_tz_aliases,
    refuse,
    statechart_report,
)
from dsl41.ir import CatalogIR
from dsl41.main_config import CONFIG_OPT, LintPolicy, selected_config
from dsl41.runner_config import tz_aliases_of
from dsl41.state_machine import EXIT_STATECHART_ERROR, STATECHART_LOG_PREFIX, StatechartError
from dsl41.time_watchdog import LoopStallWatchdog, start_loop_stall_watchdog, time_watchdog
from dsl41.status_hook import HookSettings, StatusHooks, notify_once

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime
    from types import FrameType

    from dsl41.ir import JobIR
    from dsl41.lint import Violation
    from dsl41.oracle_state import Event, TraceEntry
    from dsl41.rehearse_check import CadencePolicy
    from dsl41.runner_access import AccessControl
    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_control import ControlServer
    from dsl41.runner_ledger import LeaderLock
    from dsl41.runner_clock import VirtualClock, ZeroDelayCycleError
    from dsl41.runner_config import RuntimeProfile
    from dsl41.runner import Engine
    from dsl41.runner_history import RunRow
    from dsl41.runner_admission import DecisionIndex
    from dsl41.runner_preflight import PreflightItem
    from dsl41.semantics import SemanticSwitches
    from dsl41.reload_plan import Estate


# ------------------------------------------------------------------- runner
#
# Exit codes for the runner verbs: 0 clean (run: operator-stopped; rehearse: quiescent), 1 the
# engine/estate failed while running (EngineError, oracle refusal mid-run), 2 the run never
# started (preflight ERROR, resume gate, unreadable scenario, unreachable socket). The control-plane
# verbs (cli_control.py) read the same 0/1/2 and split 2 three ways. Exit 3 is per-verb (DL-184):
# rehearse's 3 is --check-cadence finding deviations after a clean play; run's 3 is retired. 4 is
# the control verbs' unknown outcome. 5 is reserved (DL-353).
# run's 6 is a time-half stop (concurrency-model ss4): an engine-made input's time half raised, and
# the engine stopped before it was logged. run's and rehearse's 7 is a statechart error
# (docs/statechart-engine.md ss5): a declared machine hit an assertion failure, and the engine
# stopped before any durable write of it. EXIT_STATECHART_ERROR lives in state_machine.py; a
# restart would run the same build into the same bug.

#: The one stderr line `run --on-transition-violation` prints, whatever its value.
INERT_VIOLATION_OPTION = (
    "dsl41 run: --on-transition-violation is inert and is removed at"
    " the next major release; remove it from the command line"
)
#: `run`'s exit code for a time-half stop (`TimeHalfStop`). The units' `RestartPreventExitStatus`
#: lists it: a restart would meet the same timers (deployment-runbook ss3).
EXIT_TIME_HALF_STOP = 6


def _preflight_or_exit(
    catalog: CatalogIR,
    *,
    execution: bool,
    machine_policy: str = "strict",
    as_machine: "list[str] | None" = None,
    start: "datetime | None" = None,
    default_tz: "str | None" = None,
    tz_aliases: "dict[str, str] | None" = None,
    timezone_map_source: str = "timezone map",
    semantics: "SemanticSwitches | None" = None,
    warns_to_stderr: bool = False,
    job_env: "dict[str, str] | None" = None,
    job_profile: str | None = None,
    job_shell: str | None = None,
    std_file_mode: str = "append",
    hook_configured: bool = False,
    set_job_attribute_environmentals: bool = True,
    known_unsupported: Sequence[Violation] | None = None,
) -> "list[PreflightItem]":
    """Print ss8 findings; exit 2 on any ERROR; return the WARNs for the caller to journal.

    `start` anchors the DL-56 calendar probes: run passes wall-now, rehearse its virtual --start,
    and an omitted one means now (DL-213). `default_tz` is the --timezone base zone the probes
    fall back to (DL-212). `warns_to_stderr` moves WARN lines off stdout, which rehearse
    --format json owns as one parseable document (DL-180)."""
    from dsl41.runner_preflight import MachinePolicy, preflight

    if machine_policy not in ("strict", "local-eligible"):
        raise typer.Exit(
            refuse(f"--machine-policy {machine_policy!r}: expected strict|local-eligible")
        )
    items = preflight(
        catalog,
        execution=execution,
        machine_policy=cast("MachinePolicy", machine_policy),
        as_machine=frozenset(as_machine or ()),
        start=start,
        default_tz=default_tz,
        tz_aliases=tz_aliases,
        timezone_map_source=timezone_map_source,
        semantics=semantics,
        job_env=job_env,
        job_profile=job_profile,
        job_shell=job_shell,
        std_file_mode=cast("Any", std_file_mode),
        hook_configured=hook_configured,
        set_job_attribute_environmentals=set_job_attribute_environmentals,
        known_unsupported=known_unsupported,
    )
    return _preflight_items_or_exit(
        items, warns_to_stderr=warns_to_stderr, known_reported=known_unsupported is not None
    )


def _preflight_items_or_exit(
    items: "list[PreflightItem]", *, warns_to_stderr: bool = False, known_reported: bool = False
) -> "list[PreflightItem]":
    """Report preflight and refuse ERRORs before acquiring runtime effects (DL-437, DL-41)."""
    for item in items:
        if known_reported and item.code == "known-unsupported":
            continue
        target = f" {item.job}" if item.job else ""
        typer.echo(
            f"preflight {item.severity} [{item.code}]{target}: {item.message}",
            err=warns_to_stderr or item.severity == "ERROR" or item.code == "shell",
        )
    if any(item.severity == "ERROR" for item in items):
        raise typer.Exit(refuse("preflight: refusing to run (runner-design ss8)"))
    return items


def _restart_preflight_items_or_exit(
    items: "list[PreflightItem]", config_path: Path | None
) -> None:
    """Count main-config restart's unsupported warnings; keep other preflight whole (DL-483)."""
    from dsl41.lint import Violation, lint_summary_lines

    _preflight_items_or_exit(items, known_reported=config_path is not None)
    if config_path is not None:
        findings = [
            Violation(code=item.code, severity="warn", message=item.message)
            for item in items
            if item.code == "known-unsupported"
        ]
        for line in lint_summary_lines(
            findings,
            blocks=LintPolicy().blocks,
            config_path=str(config_path),
            from_applied_estate=True,
        ):
            typer.echo(line, err=True)


def _naive_utc_arg(text: str, option: str) -> "datetime":
    from datetime import datetime

    from dsl41.canon import naive_utc

    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise typer.Exit(refuse(exc, prefix=option)) from exc
    return naive_utc(parsed)


def _spec_texts(parsed: "list[JilFile]", catalog: CatalogIR) -> "dict[str, str]":
    """job -> preserve-rendered block for the ss10 `spec` verb (`reload_plan.spec_texts`)."""
    from dsl41.reload_plan import spec_texts

    return spec_texts(parsed, catalog)


class OnViolation(str, Enum):
    """The values `run --on-transition-violation` accepts. The option is inert (DL-353)."""

    refuse = "refuse"
    continue_ = "continue"
    stop = "stop"


def run(
    ctx: typer.Context,
    files: list[Path] = ESTATE_FILES,
    run_root: Path = typer.Option(
        None,
        "--run-root",
        help="Directory for this run: the journal, runs/, logs/ and control.sock.",
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Accepted and ignored: a run root that holds engine.db always continues the"
        " run it records, and one that does not starts a new one.",
    ),  # ss7
    ui: bool = typer.Option(
        False, "--ui", help="Open the terminal UI in this terminal. Quitting it stops the run."
    ),  # ss11
    machine_policy: str = typer.Option(
        "strict",
        "--machine-policy",
        help="What to do with a job whose machine pool spans this host and"
        " others. strict refuses it. local-eligible runs it here with a"
        " warning. A job pinned to another host is always refused.",
    ),  # DL-49
    as_machine: list[str] = typer.Option(
        [],
        "--as-machine",
        help="Machine names this runner answers to. A job whose machine is"
        " one of these, directly or through insert_machine, runs here; any"
        " other machine is refused. Repeatable. Without it the runner uses"
        " its own hostname.",
        # DL-52
    ),
    timezone: str | None = TIMEZONE_OPT,
    timezone_map: Path | None = TIMEZONE_MAP_OPT,
    semantics: list[str] = SEMANTICS_OPT,
    permit_unknown: bool = PERMIT_UNKNOWN,
    properties: list[Path] = PROPERTIES,
    access_map: Path = typer.Option(
        None,
        "--access-map",
        help="TOML file mapping principals to access tiers on the control"
        " socket (docs/access-model.md). A missing or invalid file refuses"
        " startup. Without it the socket is owner-only (mode 0600). SIGHUP"
        " reloads the file.",
    ),
    on_violation: OnViolation | None = typer.Option(
        None,
        "--on-transition-violation",
        metavar="POLICY",
        help="Inert; removed at the next major release. Every"
        " state machine is a declared statechart, and none reports a broken"
        " transition, so the option changes nothing. Given, it prints a"
        " deprecation line.",
    ),
    manifest: Path | None = MANIFEST_OPT,
    environment: str | None = ENVIRONMENT_OPT,
    grace_term: float | None = typer.Option(
        None,
        "--grace-term",
        help="Seconds from TERM to KILL when a job is stopped, for this run only."
        " Default: grace_term_s in --run-root's engine.toml.",
    ),
    grace_kill: float | None = typer.Option(
        None,
        "--grace-kill",
        help="Seconds from KILL to the job's exit record, for this run only."
        " Default: grace_kill_s in engine.toml.",
    ),
    snapshot_interval: float | None = typer.Option(
        None,
        "--snapshot-interval",
        help="Seconds between snapshots of the engine's state, for this run only."
        " Default: snapshot_interval_s in engine.toml.",
    ),
    retention_days: int | None = typer.Option(
        None,
        "--retention-days",
        help="Days of journal kept behind the latest snapshot, for this run only."
        " Default: retention_days in engine.toml.",
    ),
    archive_days: int | None = typer.Option(
        None,
        "--archive-days",
        help="Days a verified copy of a pruned journal row stays in the archive database,"
        " for this run only; 0 keeps no archive. Default: archive_days in engine.toml.",
    ),
    config: str | None = CONFIG_OPT,
) -> None:
    """Run an estate on this machine with real processes and a wall clock.

    FILES form the estate, or --manifest names the estate manifest that
    declares them with their layers, timezone, map and switches.

    The engine schedules jobs by calendar, starts real processes,
    records every input in --run-root's engine.db, and listens on a
    control socket under --run-root. SIGINT, SIGTERM or 'dsl41 engine
    stop' drains it: every running job is asked to stop (TERM, then KILL
    after the grace), the engine records how each ended and exits 0.
    Jobs are tethered: when the engine dies, its jobs are terminated
    and their wrappers record it. The first run writes engine.toml with
    the default stop grace, snapshot cadence, retention and archive; the
    --grace-term, --grace-kill, --snapshot-interval, --retention-days and
    --archive-days flags override it for one run.

    While it runs, use 'dsl41 query' and 'dsl41 sendevent' from another
    terminal, or open the terminal UI with --ui here or 'dsl41 ui'
    elsewhere.

    Exit codes: 0 stopped by the operator (a drain, clean or not); 1 the
    engine or the estate failed while running, a failed shutdown record
    included; 2
    the run never started (a preflight error, a refused resume, an
    unreadable input); 6 a time-half stop (the time half of an
    engine-made input raised, and the engine stopped before logging it);
    7 a statechart error (a declared machine hit an assertion failure).
    Exits 3 and 5 are retired and unused.
    """
    # Design: runner-design ss1, ss9, ss10, ss6a
    import asyncio

    from datetime import UTC, datetime

    main_path = selected_config(
        ctx,
        config,
        bool(files) or manifest is not None,
        (
            "run_root",
            "as_machine",
            "machine_policy",
            "access_map",
            "grace_term",
            "grace_kill",
            "snapshot_interval",
            "retention_days",
            "archive_days",
        ),
    )
    if on_violation is not None:
        typer.echo(INERT_VIOLATION_OPTION, err=True)
    if main_path is not None:
        _run_main_config(main_path, ui=ui)
        return
    if run_root is None:
        raise typer.Exit(refuse("legacy run requires --run-root"))
    from dsl41.runner_clock import EngineError

    _say_starting(run_root)
    try:
        _check_genesis(run_root)
    except (OSError, EngineError) as exc:
        raise typer.Exit(refuse(exc)) from exc
    files, properties, timezone, timezone_map, semantics = estate_args(
        manifest, environment, files, properties, timezone, timezone_map, semantics
    )
    if ui:
        import_tui_or_exit_2()  # fail before the engine starts, not after
    catalog, parsed, fingerprint = load_catalog_and_ast_or_exit_2(files, permit_unknown, properties)
    tz_aliases = load_tz_aliases(timezone_map)
    check_base_tz(timezone, tz_aliases)
    overrides = load_semantics(semantics)
    from dsl41.semantics import resolve as resolve_switches

    warns = _preflight_or_exit(
        catalog,
        execution=True,
        machine_policy=machine_policy,
        as_machine=as_machine,
        start=datetime.now(UTC).replace(tzinfo=None),
        default_tz=timezone,
        tz_aliases=tz_aliases,
        timezone_map_source="timezone_map" if manifest is not None else "--timezone-map",
        semantics=resolve_switches(overrides),
    )
    from dsl41.idempotence import IdempotenceError, load_exceptions
    from dsl41.runner_clock import EngineError
    from dsl41.runner_config import runtime_profile_from_cli

    try:
        marked = {} if manifest is None else dict(load_exceptions(manifest.parent).reasons)
    except IdempotenceError as exc:
        raise typer.Exit(refuse(exc)) from exc
    # ss2.1: the launch options that change interpretation or dispatch, as one typed value;
    # `runtime_hash` tells an engine launched --timezone UTC from one launched Europe/Zurich
    profile = runtime_profile_from_cli(
        timezone=timezone,
        tz_aliases=tz_aliases,
        as_machine=as_machine,
        machine_policy=machine_policy,
        semantics=overrides,
    )
    # `_serve_run` judges every way out, a start or resume gate's refusal included (DL-581)
    raise typer.Exit(
        asyncio.run(
            _serve_run(
                catalog,
                run_root,
                resume,
                warns,
                profile=profile,
                ui=ui,
                spec_texts=_spec_texts(parsed, catalog),
                estate_fingerprint=fingerprint,
                access_map=access_map,
                non_idempotent=marked,
                overrides={
                    "grace_term_s": grace_term,
                    "grace_kill_s": grace_kill,
                    "snapshot_interval_s": snapshot_interval,
                    "retention_days": retention_days,
                    "archive_days": archive_days,
                },
            )
        )
    )


def _run_main_config(path: Path, *, ui: bool) -> None:
    """Obtain valid hook settings before any other startup refusal (DL-446)."""
    import asyncio

    from dsl41.main_config import read_document
    from dsl41.estate_manifest import read_regular, ManifestError
    from dsl41.reload_plan import RereadRefused

    try:
        raw = read_regular(path)
        document = read_document(path, raw)
        engine = document.get("engine", {})
        if not isinstance(engine, dict):
            raise ValueError("engine must be a table")
        hooks = HookSettings.model_validate(
            {key: engine[key] for key in HookSettings.model_fields if key in engine}
        )
    except (RereadRefused, ValueError, OSError, ManifestError) as exc:
        raise typer.Exit(refuse(exc)) from exc
    root_value = engine.get("run_root")
    root = (
        Path(root_value)
        if isinstance(root_value, str) and os.path.isabs(root_value) and "\x00" not in root_value
        else None
    )
    if root is not None:
        _say_starting(root)
    try:
        code = _run_main_config_checked(path, ui=ui, hooks=hooks, raw=raw)
    except typer.Exit as exc:
        # a refusal before the run: `_serve_run` attempts the delivery for its own (DL-581)
        if exc.exit_code == 2 and hooks.status_hook is not None:
            try:
                asyncio.run(notify_once(hooks.status_hook, root, "engine_refused", exit_code=2))
            except Exception:
                pass
        raise
    raise typer.Exit(code)


def _run_main_config_checked(path: Path, *, ui: bool, hooks: HookSettings, raw: bytes) -> int:
    """Prepare a new root; an existing root loads its stored capture under lock (DL-437).
    Answers the run's exit code."""
    import asyncio
    from datetime import UTC, datetime

    from dsl41 import main_config
    from dsl41.reload_plan import RereadRefused
    from dsl41.runner_clock import EngineError
    from dsl41.runner_config import RuntimeProfile
    from dsl41.semantics import resolve

    try:
        host = main_config.load_host(path, raw)
        root = Path(host.run_root)
        _check_genesis(root)
        estate = None if (root / "engine.db").exists() else main_config.prepare(path, raw)
        launch = main_config.launch_settings(host, path)
        if estate is not None and launch != estate.metadata["launch"]:
            raise RereadRefused([f"{path}: changed during preparation"])
        profile = (
            RuntimeProfile(kill_signals=main_config.load_kill_signals(path, raw))
            if estate is None
            else main_config.profile_of(estate)
        )
        catalog = CatalogIR() if estate is None else estate.catalog
        warns = []
        if estate is not None:
            _, report = main_config.emit_policy(estate, summarize=True)
            warns = _preflight_or_exit(
                catalog,
                execution=True,
                machine_policy=host.machine_policy,
                as_machine=host.as_machine,
                start=datetime.now(UTC).replace(tzinfo=None),
                default_tz=profile.default_tz,
                tz_aliases=tz_aliases_of(profile),
                timezone_map_source="estate.timezone_map",
                semantics=resolve(profile.semantics),
                job_env=profile.job_env,
                job_profile=profile.job_profile,
                job_shell=profile.job_shell,
                std_file_mode=profile.std_file_mode,
                hook_configured=hooks.status_hook is not None,
                set_job_attribute_environmentals=profile.set_job_attribute_environmentals,
                known_unsupported=report.by_code("known-unsupported"),
            )
        if ui:
            import_tui_or_exit_2()
        access = launch["access_map"]
    except (RereadRefused, EngineError, OSError) as exc:
        raise typer.Exit(refuse(exc)) from exc
    return asyncio.run(
        _serve_run(
            catalog,
            root,
            False,
            warns,
            profile=profile,
            ui=ui,
            access_map=None if access is None else Path(str(access)),
            main_config_path=path,
            captured_estate=estate,
            main_launch=launch,
            hook_settings=hooks,
        )
    )


def _attach_tui(server_path: Path, owns_run: bool) -> tuple[Any, "asyncio.Task[Any]"]:
    """Construct the `--ui` TUI and start it as a task in this loop, a client of the control
    socket ONLY (ss11). The import stays local so `--ui` is the only path that needs textual."""
    import asyncio

    from dsl41.runner_tui import RunnerApp

    tui = RunnerApp(server_path, owns_run=owns_run)
    return tui, asyncio.ensure_future(tui.run_async())


def _tui_failure(
    tui: Any, ui_task: "asyncio.Task[Any] | None", done: "set[asyncio.Task[Any]]"
) -> str | None:
    """F3 (DL-46 item 10): a raised exception is a crash; so is a nonzero `return_code`, which is
    textual's fatal-error path returning from `run_async` (`App.exit()` defaults to 0, so a
    nonzero value is never an operator stop). None when the TUI task never finished or ended
    clean."""
    if ui_task is None or ui_task not in done or ui_task.cancelled():
        return None
    tui_exc = ui_task.exception()
    if tui_exc is not None:
        return repr(tui_exc)
    if tui is not None and tui.return_code:
        return f"exit code {tui.return_code}"
    return None


def _preflight_launch(access_map: "Path | None") -> None:
    """`run`'s read-only check before anything is created: the access policy's load. A failing
    check raises the `AccessError` it met."""
    if access_map is not None:
        # the access-model ss4 refusal must write NOTHING: the loader arming runs later is called
        # here read-only, before the root is claimed. `socket_group` resolution is the loader's own
        # (DL-152), so an unknown group refuses here in the loader's words
        from dsl41.runner_access import load_policy

        load_policy(access_map, generation=1)


def _install_signal_handlers(
    stop: "Callable[[], object] | None", access: "AccessControl | None", held: "_Held"
) -> None:
    """Route SIGHUP to the access reload, or with no access map armed to one line that changes
    nothing (DL-581), and with a `stop` SIGINT and SIGTERM to it: the engine's `stop_requested`
    (a drain; a second one moves its deadline to now; in STARTING, `shutdown_during_startup`).
    Each is a plain handler of the main thread that hands its callback to the running loop. It
    is outside asyncio's own registry, so closing the loop sets no default over the ignore that
    the run's end sets. A signal that lands just before the loop sleeps is taken at its next
    wake."""
    import asyncio
    import signal as signal_mod

    loop = asyncio.get_running_loop()
    # access-model ss7: explicit reload; a failed one keeps the old policy and writes the
    # receipt, never kills the engine
    reload = _no_access_map if access is None else access.reload
    routes: dict[int, Callable[[], object]] = {signal_mod.SIGHUP: reload}
    if stop is not None:
        routes |= {signal_mod.SIGINT: stop, signal_mod.SIGTERM: stop}
    for sig, callback in routes.items():
        # off the main thread (test harnesses) the run is stoppable only by engine failure
        with contextlib.suppress(ValueError):
            signal_mod.signal(sig, _forward_to(loop, callback, held))


def _no_access_map() -> None:
    """SIGHUP with no access map armed: nothing to reload, and the engine runs on (DL-581)."""
    from dsl41.runner_journal import best_effort_report

    best_effort_report("dsl41: SIGHUP: no access map is armed; nothing was reloaded")


def _forward_to(
    loop: "asyncio.AbstractEventLoop", callback: "Callable[[], object]", held: "_Held"
) -> "Callable[[int, FrameType | None], None]":
    """A signal handler that queues `callback` on `loop`, as `loop.add_signal_handler` would.
    A callback still queued when the leave begins does nothing (DL-581)."""

    def take() -> None:
        if not held.leaving:
            callback()

    def forward(_signum: int, _frame: "FrameType | None") -> None:
        with contextlib.suppress(RuntimeError):  # a loop that already closed takes nothing
            loop.call_soon_threadsafe(take)

    return forward


def _ignore_stop_signals() -> None:
    """From the leave to the process's end, TERM, INT and HUP are ignored: the exit code is
    decided, and a signal must not end the process with a status of its own (DL-581)."""
    import signal as signal_mod

    for sig in (signal_mod.SIGINT, signal_mod.SIGTERM, signal_mod.SIGHUP):
        with contextlib.suppress(ValueError):  # off the main thread (test harnesses)
            signal_mod.signal(sig, signal_mod.SIG_IGN)


class _EarlyStops:
    """The stops that land before the engine exists, kept for it: the signal's callback may run
    after the engine is built, so a stop it brings then goes straight to the engine."""

    def __init__(self) -> None:
        self.kept = 0
        self.engine: "Engine | None" = None

    def stop(self) -> None:
        if self.engine is not None:
            self.engine.request_stop()
        else:
            self.kept += 1

    def hand_to(self, engine: "Engine") -> None:
        self.engine = engine
        for _ in range(self.kept):
            engine.request_stop()
        self.kept = 0


class _RunEnd(NamedTuple):
    """What `_await_run_end` hands `_stop_and_judge`: the loop task, the attached TUI and its
    task, and the tasks that finished."""

    loop_task: "asyncio.Task[Any]"
    tui: Any
    ui_task: "asyncio.Task[Any] | None"
    done: "set[asyncio.Task[Any]]"


async def _await_started(engine: "Engine", loop_task: "asyncio.Task[Any]") -> bool:
    """Wait for the engine loop to finish a restart's catch-up and record `engine started` at
    the barrier, or for the loop to end first: a crash, or a stop request during the catch-up,
    which records `shutdown_during_startup` and exits 0. True when it started."""
    import asyncio

    started = asyncio.ensure_future(engine.started.wait())
    await asyncio.wait({loop_task, started}, return_when=asyncio.FIRST_COMPLETED)
    started.cancel()
    return engine.started.is_set() and not loop_task.done()


async def _await_run_end(
    engine: "Engine",
    server: "ControlServer",
    loop_task: "asyncio.Task[Any]",
    ui: bool,
) -> _RunEnd:
    """Wait for the first thing that ends the run: the loop (a drain that reached STOPPED, or a
    crash), the server's failure or the attached TUI. Quitting the attached TUI drains the
    engine, as a stop signal does, and the run ends with the loop."""
    import asyncio

    failed_task = asyncio.ensure_future(server.failed.wait())
    ui_task: asyncio.Task[Any] | None = None
    tui = None
    if ui:
        tui, ui_task = _attach_tui(server.path, owns_run=True)
    waiters = {loop_task, failed_task}
    waiters |= {ui_task} if ui_task is not None else set()
    done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    if ui_task is not None and ui_task in done and not loop_task.done():
        engine.request_stop()
        await asyncio.wait({loop_task, failed_task}, return_when=asyncio.FIRST_COMPLETED)
        done |= {task for task in (loop_task, failed_task) if task.done()}
    failed_task.cancel()
    return _RunEnd(loop_task, tui, ui_task, done)


async def _stop_and_judge(
    engine: "Engine",
    server: "ControlServer",
    end: _RunEnd,
    held: "_Held",
) -> int:
    """Settle the run, then decide its exit code once (DL-581). How the run ended is read first:
    the gravest failure the engine met decides (DL-563). Then the attached TUI, the loop, the
    server and the engine are settled, and a fault met there counts (`_counted`). No exception
    leaves it. A drain's `engine stopped` line goes to `held`, which writes it last."""
    import asyncio

    from dsl41.runner_admission import TimeHalfStop

    loop_task, tui, ui_task, done = end
    tui_failure = _tui_failure(tui, ui_task, done)
    # how the loop ended, if on its own; a loop the server cancelled ended for the server's
    # error, read below. All of it is read before the settle begins
    ended = loop_task in done and not loop_task.cancelled()
    raised = loop_task.exception() if ended else None
    before = engine.failure.gravest
    gravest = before or raised
    outcome = engine.failure.cause or raised
    late = await _detach_tui(tui, ui_task, done)
    if isinstance(gravest, StatechartError) and gravest is server.statechart_error:
        # one a control handler met; the handler sent no reply, hung up and cancelled the loop
        code = _chart_report(gravest)
        # never a raw await: a loop that crashed in the same instant must not skip the teardown
        # or the report's precedence
        loop_task.cancel()
        await asyncio.wait({loop_task})
        if not loop_task.cancelled() and loop_task.exception() is not None:
            _say(f"engine failed: {loop_task.exception()}")
    elif isinstance(gravest, StatechartError):
        # an assertion failure, not a crash: every report line goes out under one prefix, and
        # its own code keeps the unit down until a fixed build runs
        # (docs/statechart-engine.md ss5)
        code = _chart_report(gravest)
        if outcome is not gravest:  # the first failure, shown beside the gravest
            _say(f"engine failed: {outcome}")
    elif isinstance(gravest, TimeHalfStop):
        # not a crash: a restart meets the same timers, so its own code keeps the unit down
        # until a fixed build runs (concurrency-model ss4)
        _say(f"engine stopped: {gravest}")
        code = EXIT_TIME_HALF_STOP
        if outcome is not gravest:
            _say(f"engine failed: {outcome}")
    elif ended and outcome is None and engine.exit_code is not None:
        # the drain reached STOPPED: a signal, `engine stop`, or quitting the attached TUI
        # (ss11: --ui tethers the run to this terminal; `dsl41 ui` attaches viewers that
        # must not stop it). Its record says whether every attempt settled (spec-drain)
        code = engine.exit_code
        if tui_failure is not None:
            _say(f"TUI failed: {tui_failure}")
            code = 1
        leaving = engine.leaving_record
        held.line = f"engine stopped: {leaving}" if leaving else "engine stopped"
    else:  # hold_open never quiesces: this is a crash
        _say(f"engine failed: {outcome}")
        code = 1
    late += await _settle_engine(engine, server, loop_task, held)
    return _counted(code, late, engine, before)


async def _detach_tui(
    tui: Any, ui_task: "asyncio.Task[Any] | None", done: "set[asyncio.Task[Any]]"
) -> list[Exception]:
    """The settle's first step: an attached TUI that is still open is told to exit and joined.
    Answers its own failure there, a raise or a nonzero return, as a fault of the settle
    (DL-581); a fault the engine meets meanwhile goes to its latch."""
    import asyncio

    if tui is None or ui_task is None or ui_task in done:
        return []
    try:
        tui.exit()  # engine crash or signal: detach the viewer first
    except Exception as exc:  # noqa: BLE001 -- a fault met in the settle counts
        ui_task.cancel()
        await asyncio.gather(ui_task, return_exceptions=True)
        _say(f"TUI failed: {exc!r}")
        return [exc]
    await asyncio.gather(ui_task, return_exceptions=True)
    failure = _tui_failure(tui, ui_task, {ui_task})
    if failure is None:
        return []
    _say(f"TUI failed: {failure}")
    return [RuntimeError(f"TUI failed: {failure}")]


async def _settle_engine(
    engine: "Engine",
    server: "ControlServer | None",
    loop_task: "asyncio.Task[Any] | None",
    held: "_Held",
) -> list[Exception]:
    """The rest of the settle in three stages, each whatever the one before it met: the loop,
    the server and its handlers, then `Engine.shutdown` (in sequence the hooks, pending
    replies, tasks and worker joins, with their join timeouts). Answers what a stage raised,
    each reported once (DL-581). A fault of the loop or of a task goes to the engine's latch (DL-563), which
    `_counted` reads."""
    import asyncio

    raised: list[Exception] = []
    # each step in the `finally` of the one before it: an exception or a cancellation in one
    # step does not skip the next (DL-145)
    try:
        if loop_task is not None:
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
    finally:
        try:
            if server is not None:
                try:
                    await server.close()
                except Exception as exc:  # noqa: BLE001 -- a fault met in the settle counts
                    raised.append(exc)
        finally:
            try:
                await engine.shutdown()
            except Exception as exc:  # noqa: BLE001 -- a fault met in the settle counts
                raised.append(exc)
            finally:
                held.settled = True  # every step ran, or was attempted
    for fault in raised:
        _say(f"engine failed: {fault}")
    return raised


async def _settled(
    engine: "Engine",
    code: int,
    held: "_Held",
    *,
    server: "ControlServer | None" = None,
    loop_task: "asyncio.Task[Any] | None" = None,
) -> int:
    """Settle an engine that the run leaves with `code` before it served: a refused access
    map or bind, a restart's preflight error, a raise (DL-581). Answers the code, counted."""
    before = engine.failure.gravest
    raised = await _settle_engine(engine, server, loop_task, held)
    return _counted(code, raised, engine, before)


def _met(code: int, engine: "Engine") -> int:
    """The code of a raise no step caught, once the engine's own faults count: not lower than
    what the engine had met, 7 for a statechart error and 6 for a time-half stop (DL-581)."""
    from dsl41.runner_admission import TimeHalfStop

    met = engine.failure.gravest
    if isinstance(met, StatechartError) and code != EXIT_STATECHART_ERROR:
        return _chart_report(met)
    if isinstance(met, TimeHalfStop) and code not in (EXIT_TIME_HALF_STOP, EXIT_STATECHART_ERROR):
        _say(f"engine stopped: {met}")
        return EXIT_TIME_HALF_STOP
    return code


def _counted(code: int, raised: list[Exception], engine: "Engine", before: Exception | None) -> int:
    """The exit code once the faults met in the settle count (DL-581): what a step raised, and
    the engine's gravest fault when the settle changed it (a subscriber's statechart error as
    the server closes or the TUI exits, a task's fault). A statechart error turns 0 or 1 into 7
    and keeps any other code; another fault turns 0 into 1. The code is not recomputed from
    the latch: a time-half stop's 6 stays 6."""
    gained = engine.failure.gravest
    late = [*raised, *([gained] if gained is not before and gained is not None else [])]
    chart = next((fault for fault in late if isinstance(fault, StatechartError)), None)
    if chart is None or code == EXIT_STATECHART_ERROR:  # a 7 has its report
        return 1 if late and code == 0 else code
    _chart_report(chart)
    if code in (0, 1):
        return EXIT_STATECHART_ERROR
    _say(f"{STATECHART_LOG_PREFIX}: the engine had already stopped with exit {code}")
    return code


def _say(line: str) -> None:
    """One line of the run's end on standard error. A stream that cannot take it changes no
    exit code (DL-581)."""
    with contextlib.suppress(Exception):
        typer.echo(line, err=True)


def _say_starting(run_root: Path) -> None:
    """The run's first line, where the root is first known and before it is locked or read:
    the engine logs each event of its lifecycle once, for an operator. A line that cannot be
    made is dropped and changes no exit code (DL-602)."""
    from dsl41.runner_journal import best_effort_report

    with contextlib.suppress(Exception):
        from dsl41.ir import tool_version

        best_effort_report(f"dsl41: engine starting: version {tool_version()}, run root {run_root}")


def _refused(exc: BaseException | str) -> int:
    """`refuse`, whose line a broken stream cannot turn into another code (DL-581)."""
    with contextlib.suppress(Exception):
        refuse(exc)
    return 2


def _chart_report(exc: StatechartError) -> int:
    """`statechart_report`, whose report a broken stream cannot turn into another code
    (DL-581)."""
    with contextlib.suppress(Exception):
        statechart_report(exc)
    return EXIT_STATECHART_ERROR


def _check_genesis(run_root: Path, *, owned: bool = False) -> None:
    """DL-443: surviving runtime evidence forbids genesis; inspect without mutation."""
    import fcntl
    import stat
    import errno
    import time

    from dsl41.runner_clock import EngineError
    from dsl41.runner_ledger import ACQUIRE_PATIENCE_S, ACQUIRE_RETRY_S
    from dsl41.runner_startup import refuse_old_root

    store = run_root / "engine.db"
    try:
        store.lstat()
    except FileNotFoundError:
        pass
    else:
        store.stat()  # a dangling store link must not select genesis
        return

    refuse_old_root(run_root)

    def refuse_evidence(path: Path) -> None:
        raise EngineError(f"{path}: runtime evidence without engine.db; restore the complete root")

    for name in ("runs", "plans", "logs"):
        path = run_root / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        try:
            first = next(path.iterdir(), None)
        except OSError as exc:
            raise EngineError(f"{path}: unreadable runtime evidence: {exc}") from exc
        if first is not None:
            refuse_evidence(first)
    for name in (
        "engine.db-wal",
        "engine.db-shm",
        "engine.db-journal",
        "control.sock",
        "perimeter.jsonl",
        "journal.jsonl",
        "wal",
    ):
        path = run_root / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        refuse_evidence(path)
    path = run_root / "leader.lock"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode):
        refuse_evidence(path)
    try:
        with path.open("rb") as stream:
            if stream.read(1):
                refuse_evidence(path)
            if not owned:
                deadline = time.monotonic() + ACQUIRE_PATIENCE_S
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if (
                            exc.errno not in (errno.EACCES, errno.EAGAIN)
                            or time.monotonic() >= deadline
                        ):
                            raise
                        time.sleep(ACQUIRE_RETRY_S)
    except OSError as exc:
        raise EngineError(f"{path}: unreadable or contended runtime evidence: {exc}") from exc


async def _validate_before_lock(
    run_root: Path,
    catalog: CatalogIR,
    profile: "RuntimeProfile",
    *,
    main_config_path: Path | None,
    main_launch: dict[str, object] | None,
    overrides: "dict[str, float | int | None] | None",
    hook_configured: bool = False,
) -> None:
    """DL-433: an invalid existing store must not gain a missing leader.lock."""
    from dsl41 import main_config
    from dsl41.runner_config import load_settings, with_host_settings
    from dsl41.runner_clock import EngineError, RealClock
    from dsl41.runner_startup import active_configuration, validate_resume, wire_from_profile

    if main_config_path is not None:
        stored = active_configuration(run_root, locked=True, check_lowering=True)
        if not stored.source_capture:
            raise EngineError("main-config restart requires a stored main-config capture")
        main_config.decoded_parts(stored.source_capture, applied=stored)
        catalog, profile = (
            stored.catalog,
            stored.profile.model_copy(update={"kill_signals": profile.kill_signals}),
        )
        assert main_launch is not None
        profile = with_host_settings(
            profile, cast(list[str], main_launch["as_machine"]), str(main_launch["machine_policy"])
        )

    settings = load_settings(run_root, create=False).overridden(**(overrides or {}))
    wiring = wire_from_profile(profile, settings=settings)
    await validate_resume(
        catalog,
        run_root,
        clock=RealClock(),
        adapters=wiring.adapters,
        enable_schedules=True,
        declared=profile,
        machines=wiring.machines,
        settings=settings,
        stored_sources=main_config_path is not None,
        hook_configured=hook_configured,
    )


async def _serve_run(
    catalog: CatalogIR,
    run_root: Path,
    resume: bool,
    warns: "list[PreflightItem]",
    *,
    profile: "RuntimeProfile",
    ui: bool = False,
    spec_texts: "dict[str, str] | None" = None,
    estate_fingerprint: "dict[str, str] | None" = None,
    access_map: "Path | None" = None,
    non_idempotent: "dict[str, str] | None" = None,
    overrides: "dict[str, float | int | None] | None" = None,
    main_config_path: Path | None = None,
    captured_estate: "Estate | None" = None,
    main_launch: dict[str, object] | None = None,
    hook_settings: HookSettings | None = None,
) -> int:
    """`dsl41 run`, from the acquire to the last teardown.

    A run root that holds `engine.db` continues the run it records, whatever `resume` says, so
    a supervisor that reruns the same command line restarts the engine; one that does not
    starts a new run only when genesis is eligible (DL-443).

    The profile is REQUIRED and is the one source of every launch option read here (timezone,
    alias table, the FW window) (DL-137); `engine.toml` with `overrides` over it is the source
    of the stop grace, the snapshot cadence, the retention and the archive.

    Every way out ends here in two parts (DL-581). The settle shuts down what the run started
    and decides the exit code once; an exception no step caught gets its code from its kind
    (`_exit_for`). Then `_Held.leave` gives back what the run held and writes its
    last line, and nothing there changes the code. Only a `BaseException` passes through."""
    held = _Held()
    try:
        # SIGHUP never ends the run: until an access map is armed it is one line (DL-581)
        _install_signal_handlers(None, None, held)
        try:
            code = await _serve(
                held,
                catalog,
                run_root,
                resume,
                warns,
                profile=profile,
                ui=ui,
                spec_texts=spec_texts,
                estate_fingerprint=estate_fingerprint,
                access_map=access_map,
                non_idempotent=non_idempotent,
                overrides=overrides,
                main_config_path=main_config_path,
                captured_estate=captured_estate,
                main_launch=main_launch,
                hook_settings=hook_settings,
            )
        except Exception as exc:  # noqa: BLE001 -- every way out is judged here (DL-581)
            code = _exit_for(exc, main_config=main_config_path is not None)
            if held.engine is not None:
                # a raise comes before any settle in `_serve`: each settle is its last step
                code = await _settled(
                    held.engine,
                    _met(code, held.engine),
                    held,
                    server=held.server,
                    loop_task=held.loop_task,
                )
        except BaseException:
            # an interrupt, an exit or a cancellation goes on unchanged once what the run holds
            # is settled, best effort, and the failed start's record is attempted (DL-581)
            if held.engine is not None and not held.settled:
                with contextlib.suppress(Exception):
                    await _settle_engine(held.engine, held.server, held.loop_task, held)
            if held.engine is not None:
                _record_shutdown(held.engine, running=held.running)
            raise
        if held.engine is not None:
            _record_shutdown(held.engine, running=held.running)
        if code == 2 and hook_settings is not None and hook_settings.status_hook is not None:
            # best effort, as the start refused: delivery is attempted before the exit (DL-446)
            with contextlib.suppress(Exception):
                await notify_once(
                    hook_settings.status_hook, run_root, "engine_refused", exit_code=2
                )
    finally:
        held.leave()
    return code


class _Held:
    """What `dsl41 run` holds as it comes to exist, for the two parts of its end (DL-581). The
    settle shuts down an engine, its bound server and its loop left unsettled by a raise; the
    leave gives back the stall watchdog, the store and the lock, and writes `line` last."""

    def __init__(self) -> None:
        self.lock: "LeaderLock | None" = None
        self.stall: LoopStallWatchdog | None = None
        self.engine: "Engine | None" = None
        self.server: "ControlServer | None" = None
        self.loop_task: "asyncio.Task[Any] | None" = None
        self.running = False
        #: every step of the engine's settle ran or was attempted; an interrupt adds none
        self.settled = False
        #: the leave began: a signal's queued callback does nothing from here
        self.leaving = False
        #: the run's last line on standard output: the drain's `engine stopped`
        self.line: str | None = None

    def leave(self) -> None:
        """The second part of the end (DL-581). TERM, INT and HUP are ignored from here to the
        process's end. Then each step is guarded alone: a failure is one line on standard
        error and the code stands, 0 included, since every commit is already durable. The
        last line is written unbuffered, and a standard stream that failed is made safe for
        the interpreter's own flush at exit."""
        from dsl41.runner_journal import best_effort

        self.leaving = True
        _ignore_stop_signals()
        if self.stall is not None:
            best_effort("the loop's stall watchdog cancel", self.stall.cancel)  # DL-574
        if self.engine is not None and self.engine.journal is not None:
            best_effort("the store's close", self.engine.journal.detach)
        if self.lock is not None:
            best_effort("the run root's lock release", self.lock.release)
        if self.line is not None:
            _last_line(self.line)
        _quiet_streams()


def _exit_for(exc: Exception, *, main_config: bool) -> int:
    """The exit code of an exception that no step of `dsl41 run` caught, by its kind
    (DL-581): a CLI exit keeps its code, a statechart error is 7, a refusal is
    2 (an `EngineError`; under --config also a `RereadRefused` or an `OSError`), and any other
    is a crash, 1, with its traceback on standard error."""
    import traceback

    from dsl41.reload_plan import RereadRefused
    from dsl41.runner_clock import EngineError

    if isinstance(exc, typer.Exit):
        return int(exc.exit_code)
    if isinstance(exc, StatechartError):
        return _chart_report(exc)
    if isinstance(exc, (RereadRefused, EngineError, OSError) if main_config else EngineError):
        return _refused(exc)
    _say("".join(traceback.format_exception(exc)).rstrip())
    return 1


def _last_line(line: str) -> None:
    """The run's last line on standard output, after what the stream still holds, with one
    unbuffered write. A stream that cannot take it is one line on standard error (DL-581). A
    stream with no descriptor (an in-process caller's capture) takes it as a write."""
    from dsl41.runner_journal import best_effort_report

    stream = sys.stdout
    try:
        stream.flush()
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            stream.write(f"{line}\n")
            stream.flush()
        else:
            os.write(fd, f"{line}\n".encode())
    except Exception as exc:  # noqa: BLE001 -- the code stands; the line is reported
        best_effort_report(f"dsl41: the last line was not written: {exc!r}")


def _quiet_streams() -> None:
    """Flush standard output and error. A stream whose flush fails is pointed at /dev/null, so
    the interpreter's own flush at exit cannot fail on it and turn the code into 120
    (DL-581)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001 -- the stream is broken; what it holds is dropped
            with contextlib.suppress(Exception):
                fd = stream.fileno()
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, fd)
                os.close(null)


async def _serve(
    held: _Held,
    catalog: CatalogIR,
    run_root: Path,
    resume: bool,
    warns: "list[PreflightItem]",
    *,
    profile: "RuntimeProfile",
    ui: bool,
    spec_texts: "dict[str, str] | None",
    estate_fingerprint: "dict[str, str] | None",
    access_map: "Path | None",
    non_idempotent: "dict[str, str] | None",
    overrides: "dict[str, float | int | None] | None",
    main_config_path: Path | None,
    captured_estate: "Estate | None",
    main_launch: dict[str, object] | None,
    hook_settings: HookSettings | None,
) -> int:
    """The body of `dsl41 run`: the checks and refusals before and under the lock, the start
    or restart, the serve and the judgment of how it ended. Answers the exit code. What it
    acquires goes on `held` as it comes to exist, for `_serve_run` to settle and leave."""
    import asyncio

    from datetime import datetime

    from dsl41.runner_startup import arm_archive, start_run, wire_from_profile
    from dsl41.runner_control import ControlServer
    from dsl41.runner_startup import resume_run as _resume_run
    from dsl41.runner_access import AccessError
    from dsl41.runner_clock import EngineError, RealClock
    from dsl41.runner_config import load_settings

    from dsl41.runner_journal import best_effort_report
    from dsl41.runner_ledger import STATE_MACHINE_VERSION, acquire_run_root
    from dsl41.reload_plan import RereadRefused

    clock = RealClock()
    try:
        _preflight_launch(access_map)
    except (EngineError, AccessError) as exc:
        return _refused(exc)
    # DL-433: optimistic validation cannot authorize an effect; ownership revalidates it.
    if (run_root / "engine.db").exists() and not (run_root / "leader.lock").exists():
        try:
            await _validate_before_lock(
                run_root,
                catalog,
                profile,
                main_config_path=main_config_path,
                main_launch=main_launch,
                overrides=overrides,
                hook_configured=hook_settings is not None and hook_settings.status_hook is not None,
            )
        except (EngineError, OSError, ValueError, RereadRefused) as exc:
            if not (run_root / "leader.lock").exists():
                return _refused(exc)
    # DL-433: the canonical lock precedes every effect and is never unlinked on refusal.
    try:
        _check_genesis(run_root)
        held.lock = lock = acquire_run_root(run_root)
    except (OSError, EngineError) as exc:
        return _refused(exc)
    # the leader lock is taken here and given back by the leave, after the store
    from dsl41.runner_journal import STORE_NAME

    resume = (run_root / STORE_NAME).exists()
    try:
        _check_genesis(run_root, owned=True)
    except (OSError, EngineError) as exc:
        return _refused(exc)
    # every SIGTERM is the lifecycle's `stop_requested`: one that lands while the engine is
    # built is kept and handed to it as soon as it exists (spec-drain)
    early = _EarlyStops()
    _install_signal_handlers(early.stop, None, held)
    # the applied estate's source baseline, which `spec_drift` compares the disk with (DL-569)
    sources: "dict[str, Any] | None" = None
    if main_config_path is not None:
        from dsl41 import main_config
        from dsl41.runner_startup import active_configuration

        try:
            if resume:
                stored = active_configuration(run_root, locked=True, check_lowering=True)
                if not stored.source_capture:
                    return _refused("main-config restart requires a stored main-config capture")
                captured_estate = main_config.decoded_parts(stored.source_capture, applied=stored)
                catalog, profile = (
                    stored.catalog,
                    stored.profile.model_copy(update={"kill_signals": profile.kill_signals}),
                )
                assert main_launch is not None
                from dsl41.runner_config import with_host_settings

                profile = with_host_settings(
                    profile,
                    cast(list[str], main_launch["as_machine"]),
                    str(main_launch["machine_policy"]),
                )

            assert captured_estate is not None
            spec_texts = _spec_texts(list(captured_estate.parsed), catalog)
            estate_fingerprint = main_config.fingerprint(captured_estate)
            sources = main_config.source_baseline(captured_estate)
            non_idempotent = captured_estate.metadata["non_idempotent"]
        except (EngineError, ValueError, RereadRefused) as exc:
            return _refused(exc)
    try:
        # read, not written: a root the restart refuses gains no file
        settings = load_settings(run_root, create=False).overridden(**(overrides or {}))
    except (EngineError, ValueError) as exc:
        return _refused(exc)
    # ONE wiring builder (DL-137): genesis and restart build adapters and scheduler from the
    # PROFILE and the settings
    try:
        wiring = wire_from_profile(profile, settings=settings)
    except EngineError as exc:
        return _refused(exc)
    restart_warnings: list[PreflightItem] = []
    try:
        if resume:
            engine = await _resume_run(
                catalog,
                run_root,
                clock=clock,
                adapters=wiring.adapters,
                enable_schedules=True,
                hold_open=True,
                lock=lock,
                # the launch options no wired object can report (machine identity and policy):
                # without them the core gate inherits them from the store and can never
                # disagree with it (DL-151)
                declared=profile,
                machines=wiring.machines,
                settings=settings,
                stored_sources=main_config_path is not None,
                hook_configured=hook_settings is not None and hook_settings.status_hook is not None,
                preflight_warnings=restart_warnings,
                lint_ignore=captured_estate.metadata["config"]["lint"]["ignore"]
                if captured_estate is not None
                else (),
            )
        else:
            engine = start_run(
                catalog,
                run_root,
                clock=clock,
                adapters=wiring.adapters,
                enable_schedules=True,
                hold_open=True,
                lock=lock,
                launched=profile,
                non_idempotent=non_idempotent,
                machines=wiring.machines,
                settings=settings,
                hook_configured=hook_settings is not None and hook_settings.status_hook is not None,
                source_capture=(
                    None if captured_estate is None else main_config.encoded_parts(captured_estate)
                ),
            )
    except StatechartError as exc:
        # a replayed input that meets one: the report names the input, and exit 7 keeps
        # the unit down (docs/statechart-engine.md ss5)
        return _chart_report(exc)
    except EngineError as exc:
        return _refused(exc)
    held.engine = engine
    if resume:
        printed = {(item.code, item.job, item.message) for item in warns}
        _restart_preflight_items_or_exit(
            [
                item
                for item in restart_warnings
                if (item.code, item.job, item.message) not in printed
            ],
            main_config_path,
        )
        warns = restart_warnings
    # the first run writes the defaults out (spec-wiring 1b); the read above already
    # refused a file that does not read
    engine.launch_settings = dict(main_launch or {})
    engine.reread_source = None if main_config_path is None else str(main_config_path)
    if hook_settings is not None and hook_settings.status_hook is not None:
        engine.status_hooks = StatusHooks(engine, hook_settings)
    load_settings(run_root)
    # DL-545: pruned rows are copied and verified first; the shutdown stops the worker
    arm_archive(engine, run_root, settings)
    if warns and engine.journal is not None:
        engine.journal.preflight(warns, engine.now_present())
    access = None
    if access_map is not None:
        # access-model ss4: a configured path that does not load REFUSES;
        # it never falls back to owner-wide authority
        from dsl41.runner_access import AccessControl

        try:
            access = AccessControl.arm(access_map, run_root)
        except AccessError as exc:
            return await _settled(engine, _refused(exc), held)
    server = ControlServer(
        engine,
        run_root / "control.sock",
        spec_texts=spec_texts,
        estate_fingerprint=estate_fingerprint,
        sources=sources,
        access=access,
    )
    # Handlers go in BEFORE the socket is bound, so a SIGHUP after this engine bound
    # control.sock is a reload, not a kill. A stop that came while the engine was built
    # (the fold) is the lifecycle's now: STARTING + stop_requested
    early.hand_to(engine)
    _install_signal_handlers(engine.request_stop, access, held)
    # the socket binds before the loop takes its first step, so every verb is served during
    # a restart's catch-up and `status` says STARTING (spec-restart §8, ruling R2)
    try:
        await server.start()
    except EngineError as exc:
        # the handlers stay until the leave, as on the success path; the tasks the restart
        # started stop before the store closes and the lock is released
        return await _settled(engine, _refused(exc), held)
    held.server = server
    engine.control_socket = server.path.absolute()
    held.loop_task = loop_task = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
    # a control handler's StatechartError stops the run as one from the loop does
    # (statechart-engine ss5): the handler cancels the loop at once and the run wakes on
    # `failed`
    server.on_statechart_error = loop_task.cancel
    # DL-574: the loop's own stall line runs from here to the leave
    held.stall = start_loop_stall_watchdog(asyncio.get_running_loop())
    if not await _await_started(engine, loop_task):
        done = {loop_task} if loop_task.done() else set()
        return await _stop_and_judge(engine, server, _RunEnd(loop_task, None, None, done), held)
    held.running = True
    typer.echo(f"engine up; control socket: {server.path}")
    # the engine logs each event of its lifecycle once, for an operator (DL-602)
    best_effort_report(
        f"dsl41: engine running: state {STATE_MACHINE_VERSION}, catalog revision"
        f" {engine.config_rev}, {len(engine.oracle.catalog.jobs)} jobs,"
        f" {'restart' if resume else 'new run'}"
    )
    if resume and captured_estate is not None:
        from dsl41.main_config import pending_source_changes
        from dsl41.runner_config import Configuration

        applied = Configuration(
            catalog=engine.oracle.catalog,
            profile=engine.profile or profile,
            source_capture=engine.source_capture,
        )
        parts = main_config.decoded_parts(applied.source_capture, applied=applied)
        with time_watchdog("scanning the estate files for changes since the start"):
            pending = pending_source_changes(parts)
        if pending > 0:
            typer.echo(
                f"{pending} pending source changes; run dsl41 reread -S {shlex.quote(str(server.path))}",
                err=True,
            )
    end = await _await_run_end(engine, server, loop_task, ui)
    # the CLI wrapper reports a statechart error as exit 7
    return await _stop_and_judge(engine, server, end, held)


def _record_shutdown(engine: "Engine", *, running: bool) -> None:
    """The engine's last record when the lifecycle wrote none. Only the lifecycle's STOPPED
    writes `clean_shutdown` or `unclean_shutdown` (spec-drain); an engine that never reached
    RUNNING records `shutdown_during_startup` and no snapshot; one that failed while running
    records nothing, so the restart's fold sees where it stopped (a drain it interrupted
    included). Best effort: a failure is one line and the code stands (DL-581)."""
    from dsl41.runner_journal import best_effort_report

    assert engine.journal is not None
    if engine.shutdown_recorded or running:
        return
    try:
        engine.journal.engine("shutdown_during_startup", engine.now_present())
    except Exception as exc:  # noqa: BLE001 -- the record is best effort; the close follows
        best_effort_report(f"dsl41: the shutdown record was not written: {exc}")


class RehearseFormat(str, Enum):
    """`rehearse --format`: one axis for what would otherwise be two flags (the DL-75 shape)."""

    text = "text"  # trace lines
    summary = "summary"  # trace lines + the per-job rollup
    json = "json"  # one document: trace + rollup


class SweepKind(str, Enum):
    """`rehearse --check-cadence --sweep` (DL-184)."""

    fail = "fail"  # one replay per producer, first run scripted to FAILURE
    flags = "flags"  # one replay per (global, region value, reset variant)


def _trace_line(entry: "TraceEntry") -> str:
    """The one spelling of a printed trace line, shared by rehearse and the journal replay."""
    return f"{entry.at.isoformat()} {entry.job} {entry.transition} [{entry.cause}]"


def _scenario_adapter(scenario: Path | None) -> "tuple[FakeAdapter, list[Event]]":
    """The rehearse scenario file, parsed into the scripted adapter and the events to inject.

    The docstring on `rehearse` states the accepted shapes. Raises
    OSError/ValueError/TypeError/KeyError; the caller owns the refusal."""
    import json as json_mod

    from dsl41.canon import is_wire_int, naive_utc
    from dsl41.oracle_state import Event
    from dsl41.runner_adapters import FakeAdapter
    from dsl41.runner_admission import AdmissionRefused, fresh_event

    script: dict[tuple[str, int], tuple[float, int] | None] = {}
    default: tuple[float, int] | None = (0.0, 0)
    park: frozenset[str] = frozenset()
    events: list[Event] = []
    if scenario is None:
        return FakeAdapter(script, default=default, park=park), events
    data = json_mod.loads(scenario.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object at the top level")
    # Every event fits its kind's payload schema before an adapter entry is read and before
    # anything is created (DL-554). An event's `at` reads as --start does (_naive_utc_arg): the
    # engine sees naive UTC only (DL-44 (5)); canon.naive_utc owns the conversion (DL-178 (j),
    # DL-179 (e)).
    raw_events = data.get("events", [])
    if not isinstance(raw_events, list):
        raise ValueError('"events": expected a list')
    for position, entry in enumerate(raw_events):
        try:
            ev = fresh_event(Event.model_validate(entry))
        except (AdmissionRefused, ValueError) as exc:
            raise ValueError(f"events[{position}]: {exc}") from exc
        events.append(ev.model_copy(update={"at": naive_utc(ev.at)}))
    adapter_spec = data.get("adapter", {})
    if not isinstance(adapter_spec, dict):
        raise ValueError('"adapter": expected an object')
    if "default" in adapter_spec:
        raw = adapter_spec["default"]
        default = None if raw is None else _scenario_completion(raw, "adapter.default")
    park_raw = adapter_spec.get("park", [])
    if isinstance(park_raw, str) or not isinstance(park_raw, list):
        raise ValueError('"adapter.park": expected a list of job names')
    park = frozenset(str(j) for j in park_raw)
    for position, entry in enumerate(adapter_spec.get("runs", [])):
        if not isinstance(entry, dict) or "job" not in entry or "run_number" not in entry:
            raise ValueError('adapter.runs entries need "job" and "run_number"')
        # the selector is read as written, never coerced (DL-554)
        if not isinstance(entry["job"], str):
            raise ValueError(f"adapter.runs[{position}].job: expected a string")
        if not is_wire_int(entry["run_number"]):
            raise ValueError(f"adapter.runs[{position}].run_number: expected an integer")
        key = (entry["job"], int(entry["run_number"]))
        if entry.get("park", False):
            if "duration_s" in entry or "exit_code" in entry:
                raise ValueError(
                    f"adapter.runs {key[0]}#{key[1]}: park excludes duration_s/exit_code"
                )
            script[key] = None
        else:
            script[key] = _scenario_completion(entry, f"adapter.runs {key[0]}#{key[1]}")
    return FakeAdapter(script, default=default, park=park), events


def _rollup(
    trace: "list[TraceEntry]", catalog_jobs: "Mapping[str, JobIR]"
) -> dict[str, dict[str, Any]]:
    """The per-job rollup rows: a run is a transition INTO STARTING and the final status is the
    last transition's target (out-of-band markers carry no "->" and count for neither).
    Never-started catalog jobs appear with runs=0; one a `status:` line made in a run state shows
    that status until a transition moves it (SEM-24, DL-561). The count stays STARTING-based
    (DL-184); the cadence check reads run_number deltas from the store."""
    from dsl41.oracle_state import seeded_status

    run_counts: dict[str, int] = {}
    final_status: dict[str, str] = {
        name: seeded
        for name, job in catalog_jobs.items()
        if (seeded := seeded_status(job.sem.initial_status)) != "INACTIVE"
    }
    for t in trace:
        _, arrow, new_status = t.transition.partition("->")
        if not arrow:
            continue
        final_status[t.job] = new_status
        if new_status == "STARTING":
            run_counts[t.job] = run_counts.get(t.job, 0) + 1
    names = sorted(set(catalog_jobs) | set(final_status))
    return {
        name: {"runs": run_counts.get(name, 0), "final_status": final_status.get(name)}
        for name in names
    }


def _rehearsal_doc(
    trace: list[TraceEntry],
    catalog_jobs: Mapping[str, JobIR],
    settlements: list[dict[str, Any]],
    open_busy: dict[str, int | None],
) -> dict[str, Any]:
    return {
        "trace": [entry.model_dump(mode="json", exclude_none=True) for entry in trace],
        "jobs": _rollup(trace, catalog_jobs),
        "schedule_settlements": settlements,
        "schedule_open_busy": open_busy,
    }


def _emit_schedule_accounting(
    settlements: list[dict[str, Any]], open_busy: dict[str, int | None]
) -> None:
    if settlements or open_busy:
        typer.echo("-- schedule accounting --")
        for interval in settlements:
            typer.echo(
                f"{interval['job']} {interval['reason']} count={interval['count']}"
                f" ({interval['first']} through {interval['last']})"
            )
        for name, count in open_busy.items():
            typer.echo(f"{name} open busy count={count if count is not None else 'unknown'}")


def _emit_rehearsal(
    trace: list[TraceEntry],
    catalog_jobs: Mapping[str, JobIR],
    *,
    fmt: RehearseFormat,
    settlements: list[dict[str, Any]],
    open_busy: dict[str, int | None],
) -> None:
    """Write rehearsal trace, run totals and schedule accounting (DL-591)."""
    import json as json_mod

    if fmt is RehearseFormat.json:
        typer.echo(
            json_mod.dumps(
                _rehearsal_doc(trace, catalog_jobs, settlements, open_busy), sort_keys=True
            )
        )
        return
    for entry in trace:
        typer.echo(_trace_line(entry))
    if fmt is RehearseFormat.summary:
        typer.echo("-- summary: runs per job --")
        for name, row in _rollup(trace, catalog_jobs).items():
            typer.echo(f"{name} runs={row['runs']} final={row['final_status'] or '-'}")
    _emit_schedule_accounting(settlements, open_busy)


def _emit_cadence_check(
    engine: "Engine",
    catalog: "CatalogIR",
    runs_before: dict[str, int],
    *,
    fmt: RehearseFormat,
    settlements: list[dict[str, Any]],
    open_busy: dict[str, int | None],
    start_dt: "datetime",
    horizon: "datetime",
    timezone: str | None,
    tz_aliases: dict[str, str] | None,
    policy: "CadencePolicy | None",
    injected_start: dict[str, int],
    injected_force: dict[str, int],
    parked_fw: frozenset[str],
    no_success: frozenset[str],
    cycle: "ZeroDelayCycleError | None",
    sweeps: "list[SweepKind]",
    adapter: "FakeAdapter",
    events: "list[Event]",
) -> None:
    """The --check-cadence report and exit (DL-184): expected bounds from a fresh Scheduler plus
    the wake-source walk, observed counts as run_number deltas, deviations exit 3. text = table;
    summary = trace + table; json = the document plus one nested cadence_check block. --sweep
    fail replays per producer through play_once; case progress goes to stderr."""
    import json as json_mod

    from dsl41.derive import derive_graph
    from dsl41.rehearse_check import (
        Interpretation,
        LostInput,
        SweepRefused,
        compare,
        expected_bounds,
        fail_sweep_producers,
        lost_lines,
        render_text,
        run_fail_sweep,
        run_flag_sweep,
        scheduled_ticks,
    )

    observed = {
        name: engine.oracle.store.runtime(name).run_number - runs_before[name]
        for name in catalog.jobs
    }
    graph = derive_graph(catalog)
    reading = Interpretation(
        default_tz=timezone, tz_aliases=tz_aliases, semantics=engine.oracle.semantics
    )
    ticks = scheduled_ticks(catalog, start=start_dt, horizon=horizon, reading=reading)
    bounds = expected_bounds(
        catalog,
        graph,
        ticks,
        injected_start=injected_start,
        injected_force=injected_force,
        policy=policy,
        parked=parked_fw,
        no_success_exit=no_success,
    )
    check = compare(catalog, bounds, observed, start=start_dt, horizon=horizon, cycle=cycle)
    if sweeps and cycle is not None:
        # an aborted happy play leaves truncated, spin-inflated counts, a baseline of fiction
        # that would burn the whole instant budget per case. The cycle finding already exits 3;
        # the sweeps list omits what did not run.
        typer.echo("sweeps skipped: the happy path tripped the zero-delay guard", err=True)
    elif sweeps:
        progress = lambda line: typer.echo(line, err=True)  # noqa: E731
        # every sweep plays to its end; the inputs they lost are reported together
        lost: list[LostInput] = []
        if SweepKind.fail in sweeps:
            try:
                cases, sweep_findings = run_fail_sweep(
                    catalog,
                    observed,
                    bounds,
                    adapter,
                    events,
                    start=start_dt,
                    horizon=horizon,
                    reading=reading,
                    producers=fail_sweep_producers(catalog, graph),
                    parked=parked_fw,
                    progress=progress,
                )
            except SweepRefused as exc:
                lost.extend(exc.lost)
            else:
                check.sweeps.append(SweepKind.fail.value)
                check.fail_sweep = cases
                check.findings.extend(sweep_findings)
        if SweepKind.flags in sweeps:
            try:
                fcases, flag_findings, uncovered = run_flag_sweep(
                    catalog,
                    graph,
                    ticks,
                    adapter,
                    events,
                    start=start_dt,
                    horizon=horizon,
                    reading=reading,
                    injected_start=injected_start,
                    injected_force=injected_force,
                    policy=policy,
                    parked=parked_fw,
                    no_success_exit=no_success,
                    progress=progress,
                )
            except SweepRefused as exc:
                lost.extend(exc.lost)
            else:
                check.sweeps.append(SweepKind.flags.value)
                check.flag_sweep = fcases
                check.flag_uncovered = uncovered
                check.findings.extend(flag_findings)
        if lost:
            for line in lost_lines(lost):
                typer.echo(line, err=True)
            raise typer.Exit(1)
    trace = engine.oracle.trace()
    if fmt is RehearseFormat.json:
        doc = _rehearsal_doc(trace, catalog.jobs, settlements, open_busy)
        doc["cadence_check"] = check.model_dump(mode="json")
        typer.echo(json_mod.dumps(doc, sort_keys=True))
    else:
        if fmt is RehearseFormat.summary:
            for t in trace:
                typer.echo(_trace_line(t))
        for line in render_text(check):
            typer.echo(line)
        _emit_schedule_accounting(settlements, open_busy)
    if check.findings:
        raise typer.Exit(3)


def _scenario_completion(raw: object, where: str) -> tuple[float, int]:
    """One scenario completion, in BOTH spellings: the list `[duration_s, exit_code]` and the
    runs-entry object `{"duration_s": S, "exit_code": C}`. Malformed shapes refuse with the two
    accepted forms named."""
    from dsl41.canon import is_wire_int

    if isinstance(raw, dict):
        if "duration_s" not in raw or "exit_code" not in raw:
            raise ValueError(f"{where}: object form needs duration_s and exit_code")
        duration, code = raw["duration_s"], raw["exit_code"]
    elif isinstance(raw, list) and len(raw) == 2:
        duration, code = raw
    else:
        raise ValueError(
            f'{where}: expected [duration_s, exit_code] or {{"duration_s": S, "exit_code": C}}'
        )
    # a scripted result is read as written, never coerced: `true` is no exit code (DL-554)
    if not (is_wire_int(duration) or isinstance(duration, float)):
        raise ValueError(f"{where}: duration_s: expected a number, got {duration!r}")
    if not is_wire_int(code):
        raise ValueError(f"{where}: exit_code: expected an integer, got {code!r}")
    return float(duration), int(code)


def _rehearsal_engine(
    catalog: CatalogIR,
    run_root: "Path | None",
    clock: "VirtualClock",
    adapters: "dict[str, FakeAdapter]",
    *,
    timezone: "str | None",
    tz_aliases: "dict[str, str] | None",
    overrides: "dict[str, str]",
) -> "Engine":
    """The engine `rehearse` plays: genesis of `run_root`'s store when one was named, else of a
    `MemoryStore`. An `EngineError` is a refusal."""
    from dsl41.runner_clock import EngineError
    from dsl41.runner_config import runtime_profile_from_cli
    from dsl41.runner_startup import start_run

    # the profile the rehearsal interprets the estate under, its timezone above all, belongs in
    # the configuration row, or the record claims a run it did not make (ss2.1)
    launched = runtime_profile_from_cli(
        timezone=timezone, tz_aliases=tz_aliases, semantics=overrides
    )
    try:
        return start_run(
            catalog,
            run_root,
            clock=clock,
            adapters=adapters,
            enable_schedules=True,
            launched=launched,
        )
    except EngineError as exc:
        raise typer.Exit(refuse(exc)) from exc


def rehearse(
    ctx: typer.Context,
    files: list[Path] = ESTATE_FILES,
    scenario: Path = typer.Option(
        None,
        "--scenario",
        help="JSON scenario with scripted job outcomes and events to inject."
        " An event's instant may carry a zone and is read as UTC when it has none."
        " The shape is described above.",
    ),
    start: str = typer.Option(
        None, "--start", help="Virtual clock start as an ISO datetime. Defaults to now, UTC."
    ),
    hours: float = typer.Option(
        24.0,
        "--hours",
        help="Horizon. The rehearsal ends when no work remains before start + HOURS.",
    ),
    output: RehearseFormat = typer.Option(
        RehearseFormat.text,
        "--format",
        metavar="FORMAT",
        help="text: trace lines. summary: trace plus per-job run counts and"
        " final statuses. Both append non-empty schedule-refusal lists."
        " json: one document with trace, jobs and both refusal counts. With"
        " --check-cadence, text is the comparison table, summary is trace"
        " plus table; both append non-empty refusal lists."
        " json gains a cadence_check block.",
    ),
    check_cadence: bool = typer.Option(
        False,
        "--check-cadence",
        help="Compare each job's run count with its computed bound and"
        " exit 3 on deviations. Latch effects across days need --hours 48"
        " or more.",
    ),  # DL-182
    cadence_policy: Path = typer.Option(
        None,
        "--cadence-policy",
        help="JSON file of declared cadence exceptions. The shape is"
        " described above. Needs --check-cadence.",
    ),
    sweep: list[SweepKind] = typer.Option(
        None,
        "--sweep",
        metavar="SWEEP",
        help="Extra cadence plays, fail or flags, as described above."
        " Repeatable. Needs --check-cadence. Cannot be combined with"
        " --run-root.",
    ),
    timezone: str | None = TIMEZONE_OPT,
    timezone_map: Path | None = TIMEZONE_MAP_OPT,
    semantics: list[str] = SEMANTICS_OPT,
    run_root: Path = typer.Option(
        None, "--run-root", help="Also write the record to engine.db under this directory."
    ),
    permit_unknown: bool = PERMIT_UNKNOWN,
    properties: list[Path] = PROPERTIES,
    manifest: Path | None = MANIFEST_OPT,
    environment: str | None = ENVIRONMENT_OPT,
    config: str | None = CONFIG_OPT,
) -> None:
    r"""Play an estate under a virtual clock and print what would happen.

    Rehearsal runs the same engine as 'run' with scripted job outcomes,
    so a 24-hour estate plays in seconds. The printed trace shows what
    production would do. FILES form the estate, or --manifest names the
    estate manifest that declares them, as for 'run'.

    Scenario file (JSON, every key optional):
      {"adapter": {"default": \[duration_s, exit_code]
                              | {"duration_s": S, "exit_code": C} | null,
                   "park": \[job, ...],
                   "runs": \[{"job": J, "run_number": N,
                             "duration_s": S, "exit_code": C}
                            | {"job": J, "run_number": N, "park": true}, ...]},
       "events": \[{"at": ISO, "kind": KIND, "payload": {...}}, ...]}
    A null default parks every unscripted run, so the script drives
    completions. "park" parks every run of the named jobs, for example a
    file watcher that must not fire. A runs entry with "park": true parks
    that one run. Precedence: runs entry, then park, then default.

    --check-cadence plays the rehearsal and compares each job's run count
    with a computed bound. Deviations exit 3. Jobs whose bound cannot be
    computed are reported as unchecked. Scenario events are limited to
    STARTJOB, FORCE_STARTJOB and SET_GLOBAL, and unscripted file watchers
    are parked. --cadence-policy declares intended exceptions:
      {"schema_version": 1,
       "policies": {JOB: {"max_runs": N | null, "reason": "..."}}}
    null means unchecked. The reason is printed in the report.

    --sweep fail replays the estate once per upstream job, with that
    job's first run failing. Jobs that then run fewer times are listed
    as suppressed runs. A job that runs more often than its bound still
    deviates and exits 3. Box, parked and retrying producers are reported
    as skipped or inconclusive rather than covered.

    --sweep flags replays the estate once per global, per value its
    conditions test, with and without a reset. Consumers gated by that
    global are checked under the pinned value. Globals past the case
    ceiling stay unchecked and are named in the report.

    Exit codes: 0 the estate went quiet within the horizon; 1 the engine
    or the estate failed while playing; 2 the rehearsal never started
    (an unreadable input or scenario); 3 --check-cadence found
    deviations.
    """
    # Design: runner-design ss9, DL-182, DL-184, SEM-09, DL-180, L022 (dynamic)
    import asyncio

    from datetime import UTC, datetime, timedelta

    from dsl41.oracle_state import OracleError
    from dsl41.runner_clock import EngineError, VirtualClock, ZeroDelayCycleError
    from dsl41.semantics import resolve as resolve_switches

    main_path = selected_config(ctx, config, bool(files) or manifest is not None)
    prepared = None
    if main_path is not None:
        from dsl41 import main_config
        from dsl41.reload_plan import RereadRefused

        try:
            prepared = main_config.prepare(main_path)
        except RereadRefused as exc:
            raise typer.Exit(refuse(exc)) from exc
        if run_root is not None and (
            run_root.resolve().is_relative_to(
                Path(prepared.metadata["launch"]["run_root"]).resolve()
            )
            or Path(prepared.metadata["launch"]["run_root"])
            .resolve()
            .is_relative_to(run_root.resolve())
        ):
            raise typer.Exit(
                refuse(
                    "rehearsal --run-root must differ from the engine run root and cannot contain or lie inside it"
                )
            )
        _, report = main_config.emit_policy(prepared)
        profile = main_config.profile_of(prepared)
        tz_aliases: dict[str, str] | None = tz_aliases_of(profile)
        timezone_map_source = "estate.timezone_map"
        timezone, overrides = profile.default_tz, profile.semantics
        catalog = prepared.catalog
    else:
        files, properties, timezone, timezone_map, semantics = estate_args(
            manifest, environment, files, properties, timezone, timezone_map, semantics
        )
        catalog, _, _ = load_catalog_and_ast_or_exit_2(files, permit_unknown, properties)
        overrides = load_semantics(semantics)
        tz_aliases = load_tz_aliases(timezone_map)
        timezone_map_source = "timezone_map" if manifest is not None else "--timezone-map"
    if cadence_policy is not None and not check_cadence:
        raise typer.Exit(refuse("--cadence-policy requires --check-cadence"))
    sweeps = list(sweep or [])
    if sweeps and not check_cadence:
        raise typer.Exit(refuse("--sweep requires --check-cadence"))
    if sweeps and run_root is not None:
        raise typer.Exit(
            refuse(
                "--sweep refuses --run-root: a sweep replays the estate, one journal claims one run"
            )
        )
    start_dt = (
        _naive_utc_arg(start, "--start")
        if start
        else datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    )
    check_base_tz(timezone, tz_aliases)
    switches = resolve_switches(overrides)
    warns = _preflight_or_exit(
        catalog,
        execution=False,
        start=start_dt,
        default_tz=timezone,
        tz_aliases=tz_aliases,
        timezone_map_source=timezone_map_source,
        semantics=switches,
        warns_to_stderr=output is RehearseFormat.json,
        job_shell=profile.job_shell if main_path is not None else None,
        job_profile=profile.job_profile if main_path is not None else None,
        std_file_mode=profile.std_file_mode if main_path is not None else "append",
        known_unsupported=report.by_code("known-unsupported") if prepared is not None else None,
    )
    try:
        adapter, events = _scenario_adapter(scenario)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise typer.Exit(refuse(exc, prefix=f"scenario {scenario}")) from exc
    parked_fw: frozenset[str] = frozenset()
    no_success: frozenset[str] = frozenset()
    policy = None
    injected_start: dict[str, int] = {}
    injected_force: dict[str, int] = {}
    if check_cadence:
        from dsl41.rehearse_check import CadenceCheckError, check_adapter, load_policy
        from dsl41.rehearse_check import scenario_budgets

        try:
            if cadence_policy is not None:
                policy = load_policy(cadence_policy, catalog)
            injected_start, injected_force = scenario_budgets(events)
        except CadenceCheckError as exc:
            raise typer.Exit(refuse(exc)) from exc
        adapter, parked_fw, no_success = check_adapter(catalog, adapter)
    clock = VirtualClock(start_dt)
    adapters = {"CMD": adapter, "FW": adapter}
    engine = _rehearsal_engine(
        catalog,
        run_root,
        clock,
        adapters,
        timezone=timezone,
        tz_aliases=tz_aliases,
        overrides=overrides,
    )
    if warns and engine.journal is not None:
        engine.journal.preflight(warns, start_dt)
    runs_before = {name: engine.oracle.store.runtime(name).run_number for name in catalog.jobs}
    for ev in events:
        engine.inject(ev, source="control")
    horizon = start_dt + timedelta(hours=hours)

    async def _play() -> None:
        try:
            await engine.run_until_quiescent(horizon)
        finally:
            await engine.shutdown()

    from dsl41.runner_journal import schedule_settlements

    cycle: ZeroDelayCycleError | None = None
    settlements: list[dict[str, Any]] = []
    try:
        asyncio.run(_play())
        if engine.journal is not None:
            settlements = schedule_settlements(engine.journal.store)
    except ZeroDelayCycleError as exc:
        if not check_cadence:
            typer.echo(f"rehearse failed: {exc}", err=True)
            raise typer.Exit(1) from exc
        cycle = exc  # the check's own finding, not a shell failure (DL-184)
    except (EngineError, OracleError) as exc:
        typer.echo(f"rehearse failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    finally:
        if engine.journal is not None:
            engine.journal.close()
    from dsl41.rehearse_check import lost_inputs, lost_lines

    lost = lost_inputs(engine)
    if lost:
        # a scripted event the dry apply refused never reached the trace, and a quarantined
        # engine-made input applied its time half only: no silent loss, so each is named and the
        # play fails (concurrency-model ss4)
        for line in lost_lines(lost):
            typer.echo(line, err=True)
        raise typer.Exit(1)
    open_busy = {
        name: count
        for name in sorted(catalog.jobs)
        if (count := engine.open_schedule_skips(name, horizon)) != 0
    }
    if not check_cadence:
        _emit_rehearsal(
            engine.oracle.trace(),
            catalog.jobs,
            fmt=output,
            settlements=settlements,
            open_busy=open_busy,
        )
        return
    _emit_cadence_check(
        engine,
        catalog,
        runs_before,
        fmt=output,
        settlements=settlements,
        open_busy=open_busy,
        start_dt=start_dt,
        horizon=horizon,
        timezone=timezone,
        tz_aliases=tz_aliases,
        policy=policy,
        injected_start=injected_start,
        injected_force=injected_force,
        parked_fw=parked_fw,
        no_success=no_success,
        cycle=cycle,
        sweeps=sweeps,
        adapter=adapter,
        events=events,
    )


# ------------------------------------------------- reading a run back


def journal(
    journal_file: Path = typer.Argument(
        ...,
        help="What to replay: a run root, or its engine.db.",
    ),
    files: list[Path] = typer.Argument(
        None,
        help="JIL files of the run's catalog. Optional: without them the"
        " catalog is the one the run root's store recorded.",
    ),  # DL-142
    permit_unknown: bool = PERMIT_UNKNOWN,
    properties: list[Path] = PROPERTIES,
) -> None:
    """Replay a run's journal and print the reconstructed trace.

    The store records inputs only. Events and the trace are recomputed
    from them, never stored. Replay refuses when the catalog it is
    replayed against does not hash to the one the store recorded.

    The catalog argument is optional. Without it, the catalog comes
    from the run root's own store. With it, the given FILES are
    checked against the store's catalog hash. --permit-unknown and -p
    apply only to the files you give.

    A stored record the replay does not need that does not read is
    left out and named in a warning line on stderr.

    Exit codes: 0 replayed; 2 refused (a catalog hash mismatch, a row
    that does not decode, or an input, decision or configuration
    record that does not read).
    """
    # Design: runner-design ss7, DL-142, DL-424
    from dsl41.oracle_state import OracleError
    from dsl41.runner_clock import EngineError
    from dsl41.reload_diff import catalog_hash_v2
    from dsl41.runner_journal import StoreReplay, load_configuration, open_reader, replay_store
    from dsl41.runner_ledger import STATE_MACHINE_VERSION

    supplied = load_catalog_or_exit_2(files, permit_unknown, properties) if files else None
    try:
        store = open_reader(journal_file)
    except (OSError, EngineError) as exc:
        raise typer.Exit(refuse(exc)) from exc
    try:
        try:
            meta = store.meta()
            if meta.get("state_version") != str(STATE_MACHINE_VERSION):
                raise EngineError(
                    f"{journal_file}: state version {meta.get('state_version')}, this build"
                    f" derives {STATE_MACHINE_VERSION}: one executable replays only what its"
                    " own state machine wrote (DL-424)"
                )
            # its digest and its type checked, naming the rev and the field (DL-585)
            configuration = load_configuration(
                store, store.current_config_rev(), where=str(journal_file)
            )
        except (OSError, EngineError) as exc:
            raise typer.Exit(refuse(exc)) from exc
        if supplied is not None and catalog_hash_v2(supplied) != configuration.catalog_hash:
            raise typer.Exit(
                refuse(
                    "catalog hash mismatch: the estate differs from the one this"
                    " store ran (runner-design ss7: no silent semantic drift)"
                )
            )
        # SEM-35: the run's own alias table (DL-151), since a `ujo_timezones` name is site-local
        # and lives in the profile. The semantic switches (DL-252) and the base zone (DL-253)
        # come from the same profile, so the replay reads a condition as the engine that wrote
        # it did; the replay reads both from the store's configuration rows, each from where an
        # update applied it. A pruned store replays from its latest snapshot, as a restart does
        try:
            replayed: StoreReplay = replay_store(store, where=str(journal_file))
        except (OracleError, EngineError) as exc:
            raise typer.Exit(refuse(exc, prefix="replay failed")) from exc
    finally:
        store.close()
    records, replay = replayed.records, replayed.replay
    # a record that does not read is named and left out; the trace is what the rest gives
    for _, line in replayed.damaged:
        typer.echo(f"warning: {line}", err=True)
    if replayed.anchor is not None:
        since = replayed.anchor.position.last_at
        stamp = since.isoformat() if since is not None else "its first record"
        typer.echo(f"trace since the snapshot at {stamp}; `dsl41 runs` has the history")
    for entry in replayed.oracle.trace():
        typer.echo(_trace_line(entry))
    for line in _rejection_lines(records, replay.decisions):
        typer.echo(line)


def _rejection_lines(records: list[dict[str, Any]], decisions: "DecisionIndex") -> list[str]:
    """The narration beside the trace: one line per engine-made input the store rejected (a
    stale completion, a quarantined input) and one per quarantine (`engine_apply_faulted`,
    concurrency-model ss4) whatever its source. Unprefixed, like the trace lines; nothing
    replayed reads it."""
    from dsl41.runner_admission import describe_input
    from dsl41.runner_journal import read_attempts

    lines = []
    for attempt in read_attempts(records):
        decided = decisions.for_index(attempt.index)
        if decided is None or decided.decision != "rejected":
            continue
        if not attempt.engine_made and decided.code != "engine_apply_faulted":
            continue
        lines.append(
            f"{attempt.at.isoformat()} rejected input {attempt.index}"
            f" ({describe_input(attempt)}): {decided.code}: {decided.reason}"
        )
    return lines


class RunsFormat(str, Enum):
    table = "table"
    json = "json"
    csv = "csv"


def _runs_table(rows: list[RunRow]) -> list[str]:
    """table format: fixed-width columns, sorted (job, started_at) by the caller, plus a labelled
    break wherever the SAME job's rows cross a definition change (`runner_history` decision 4;
    never a hidden line, never a refusal to print). A row whose definition is not known shows
    `?` for what needs it and takes no part in a break: the next known row is compared with
    the last known one (decision 7, DL-555)."""
    header = (
        f"{'JOB':<32} {'RUN':>4} {'STARTED_AT':<26} {'DURATION_S':>10}"
        f" {'STATUS':<11} {'CLOCK':<7} {'HASH':<10} BOX"
    )
    from dsl41.runner_history import definition_change

    def short(digest: str | None) -> str:
        return "?" if digest is None else digest[:10]

    lines = [header]
    previous: RunRow | None = None
    for row in rows:
        known = row.definition_unknown is None
        if known and previous is not None and previous.job == row.job:
            change = definition_change(previous, row)
            if change == "definition":
                lines.append(
                    f"  -- {row.job}: definition changed"
                    f" {short(previous.job_hash)} -> {short(row.job_hash)} --"
                )
            elif change == "catalog":
                lines.append(
                    f"  -- {row.job}: catalog changed {short(previous.catalog_hash)} ->"
                    f" {short(row.catalog_hash)} (estate-wide: no per-job fingerprint here) --"
                )
        duration = "-" if row.duration_s is None else f"{row.duration_s:.1f}"
        status = row.status or "?"
        box = row.box_name or ("-" if known else "?")
        lines.append(
            f"{row.job:<32} {row.run_number:>4} {row.started_at.isoformat():<26}"
            f" {duration:>10} {status:<11} {row.clock_source:<7}"
            f" {short(row.catalog_hash):<10} {box}"
        )
        if known:
            previous = row
    return lines


def runs(
    run_roots: list[Path] = typer.Argument(
        ...,
        help="Run roots (the --run-root of 'dsl41 run').",
    ),
    job: str = typer.Option(None, "--job", help="Only this job's rows."),
    since: str = typer.Option(
        None, "--since", help="Only runs started at or after this ISO 8601 instant."
    ),
    output_format: RunsFormat = typer.Option(
        RunsFormat.table,
        "--format",
        help="table: human-readable, with a marked break at every catalog"
        " change. json or csv: every field, with catalog_hash on each row whose"
        " definition is known.",
    ),
) -> None:
    """List the run history of one or more run roots.

    One row per job run, built from each root's journal, manifest and
    spool: when it started, how long it took, and how it ended. Command
    and file-watch runs and boxes each get rows. Rows
    sort by job and start time across all the roots given. Where the
    catalog changed between runs, the table marks the break instead of
    blending the series. A run whose definition is not known still gets
    its row, marked, and one warning line on stderr. So does a stored
    record that does not read and is left out.

    This command reads files only. It needs no running engine and no
    socket.

    Exit codes: 0 history printed; 2 a root could not be read.
    """
    # Design: DL-113; not a control-protocol verb
    from dsl41.runner_history import RunHistoryError, read_run_roots, run_order

    since_at = None if since is None else _naive_utc_arg(since, "--since")
    rows: list[RunRow] = []
    unknown: list[str] = []
    damaged: list[str] = []
    try:
        for run_root in run_roots:
            read = read_run_roots([run_root], job=job, since=since_at, damaged=damaged)
            rows.extend(read)
            # one line per run whose definition is not known, naming its root (DL-555)
            unknown.extend(
                f"warning: {run_root}: {row.job} run {row.run_number}:"
                f" definition_unknown={row.definition_unknown}: neither the history index,"
                " the snapshot nor the replay holds the rev the run opened under, so its row"
                " has no hashes, no box and no verdict from a bare exit code"
                for row in read
                if row.definition_unknown is not None
            )
    except RunHistoryError as exc:
        raise typer.Exit(refuse(exc)) from exc
    rows.sort(key=run_order)
    # a record that does not read is named and left out; the rest is shown (DL-585)
    for line in damaged:
        typer.echo(f"warning: {line}", err=True)
    for line in unknown:
        typer.echo(line, err=True)

    if any(row.fidelity == "records_only" for row in rows):
        # Loud on stderr as well as on the row, because the one degraded field that MISLEADS
        # rather than omits is `status`.
        typer.echo(
            "warning: some run roots have no stored inputs, so their rows are"
            " fidelity=records_only: no box rows, no box_name/started_by/job_hash,"
            " and a run closed by KILLJOB or term_run_time reads as RUNNING",
            err=True,
        )

    if any(row.fidelity == "partial" for row in rows):
        typer.echo(
            "warning: some run roots are pruned, so the rows of runs that began before"
            " their latest snapshot are fidelity=partial: their status comes from the"
            " snapshot and the records after it, and one that ended before it with no"
            " retained record of how reads as UNKNOWN",
            err=True,
        )

    if any(row.undecided for row in rows):
        # Same posture as the fidelity warning above (DL-156): the flag rides on every row, and
        # the stderr sentence is emitted for every format.
        typer.echo(
            "warning: some rows are undecided: their newest completion was admitted"
            " and its decision record was never written (the crash window), so the"
            " records do not decide it -- each such row's status stands on what the"
            " records do decide; a full-fidelity read (stored inputs present)"
            " replays the gate and decides them",
            err=True,
        )

    if output_format is RunsFormat.json:
        import json as json_mod

        typer.echo(
            json_mod.dumps([row.model_dump(mode="json") for row in rows], indent=2, sort_keys=True)
        )
    elif output_format is RunsFormat.csv:
        import csv as csv_mod
        import io

        from dsl41.runner_history import RunRow as _RunRow

        fields = list(_RunRow.model_fields.keys())

        def cell(value: object) -> object:
            # csv and json agree on spelling: `--format json` prints true/false, and csv.writer
            # would print Python True/False; `undecided` is the first bool column
            if value is None:
                return ""
            if isinstance(value, bool):
                return "true" if value else "false"
            return value

        buf = io.StringIO()
        writer = csv_mod.writer(buf)
        writer.writerow(fields)
        for row in rows:
            dump = row.model_dump(mode="json")
            writer.writerow([cell(dump[f]) for f in fields])
        typer.echo(buf.getvalue(), nl=False)
    else:
        for line in _runs_table(rows):
            typer.echo(line)
    raise typer.Exit(0)
