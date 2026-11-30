"""Taking possession of a run root: genesis and restart (DL-74, DL-106, DL-424, DL-433).

The Engine is the single-writer loop over a live estate. What lives here runs once per
incarnation, before that loop takes its first step: it creates or opens the run root's store
under its lock, restores and replays it, and hands back an Engine whose loop catches up with what
the last incarnation left open. The name avoids "lifecycle", which DL-42 gives to the wrapper
tier.

A run root holds `engine.db` (the store), `leader.lock`, `engine.toml`, `runs/` (the wrapper
spools) and `plans/`.

A restart is the live engine starting with a non-empty state (spec-restart). The engine is always
up, an engine death ends every running attempt, and at restart the engine owns nothing alive. No
step of the restart waits on a wrapper or a record; the one wait is the start-up function's grace
(step 3, DL-580):

1. refuse before the first write: `flock leader.lock` with the holder named; the store's
   `state_version`, its `root_id` and its clock domain; a launch estate
   other than the applied configuration or the open update's candidate, job by job; an open
   update's missing plan directory;
2. fold: the snapshot and the tail into the oracle, the frontiers, the decisions, the evidence,
   the open table, the update in STOPPING with its filter (`EngineUpdate.resume`); every open
   attempt instantiated in the attempt tier, in SPAWNING; file watches taken up from
   `watch.jsonl` (DL-242);
3. the start-up function (`EngineStops.startup_scan`): on Linux every process that carries this
   run root's marker gets TERM, then the grace, then KILL, before the loop's first step. It reads
   no attempt, no spool and no record;
4. the catch-up, as steps of the loop: one reading of each open attempt's spool, in seq order,
   with no wait (`spawn_recorded`, its recorded stop, then its record or `engine_died`); then
   the owed plans in seq order and the pending starts; then the time jump, after which the
   barrier lifts: the deferred dispatches go and `engine started` is recorded with the scheduler
   ticks missed while down (E9).

An attempt whose records do not read is quarantined: one `unobservable` outcome with cause
`quarantined`, its job held with the evidence, the engine up.
The plans follow the interruption rule (spec-wiring 2b): a natural end or a failed launch
completes; a stopped or unobservable attempt is dropped when its job left the catalog or the
oracle ended its run, held when its job is named in `non-idempotent.toml`, and otherwise run
again as a new attempt of the same run with the same invocation. A recovered plan step is
stamped at its recorded end, between the admission frontier and engine time in the real
domain (DL-493), and fed before any outage deadline. The engine lifecycle leaves STARTING
at the barrier (`replay_done`). A restart from a snapshot opens its trace with a `RESTART`
line: the trace covers what follows the snapshot.

`start_run` is genesis: an empty store has nothing to replay or catch up with, and its start
makes no scan.
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import os
import uuid

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from dsl41 import runner
from dsl41.display_time import format_local_at
from dsl41.engine_charts import ENGINE_STOP, AttemptOutcome, ExitRecord
from dsl41.ir import CatalogIR, JobIR
from dsl41.reload_diff import catalog_hash_v2
from dsl41.oracle import Oracle
from dsl41.oracle_state import LIVE, Event, JobRuntime
from dsl41.runner import (
    Deferred,
    Engine,
    adapter_switch,
    facts_of,
    refit_adapters,
)
from dsl41.runner_adapters import (
    SPAWN_FILE,
    STATUS_FILE,
    JobAdapter,
    read_spool_record,
    read_watch_log,
)
from dsl41.runner_archive import ArchiveWorker
from dsl41.runner_clock import Clock, EngineError
from dsl41.runner_config import (
    Configuration,
    EngineSettings,
    RuntimeProfile,
    oracle_reading,
    profile_drift,
    switches_of,
    to_us,
    tz_aliases_of,
    with_host_settings,
)
from dsl41.runner_journal import (
    CONTENT_FAULTS,
    STORE_NAME,
    best_effort,
    best_effort_report,
    Journal,
    OpenAttempt,
    Position,
    ReplayFault,
    Snapshot,
    StoredStateRefused,
    Tail,
    changed_jobs,
    check_record,
    check_seeded,
    read_snapshot,
    read_tail,
    discharged_record,
    dispatched_runs,
    first_rev,
    load_configuration,
    pending_record,
    replay_inputs,
    restore_oracle,
)
from dsl41.runner_ledger import STATE_MACHINE_VERSION, LeaderLock, acquire_run_root
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_store import Record, SqliteStore, Store, StoreError, UnreadableRecord
from dsl41.runner_transitions import begin as begin_transitions
from dsl41.runner_transitions import settle_history
from dsl41.semantics import ADAPTER_SWITCHES, SCHEDULER_SWITCHES, check_overrides
from dsl41.state_machine import Executor


if TYPE_CHECKING:
    from dsl41.runner_preflight import PreflightItem
    from dsl41.runner_update import OpenedPlan


def _derive_runtime_profile(
    scheduler: Scheduler | None,
    adapters: Mapping[str, JobAdapter],
    base: RuntimeProfile | None,
    declared: RuntimeProfile | None = None,
) -> RuntimeProfile:
    """The runtime profile the engine is actually wired with (period-model ss2.1, DL-130).

    The profile describes the machine that runs, not the flags somebody typed: an embedder that
    builds a Europe/Zurich scheduler would otherwise record UTC while every tick is shifted. So
    the wired components are read back (the scheduler's timezone and switches, the adapters'
    windows and switches) over `base` for the fields the engine cannot see. `declared` is what
    the launcher was invoked with; it supplies the machine identity and policy, which no wired
    object reports (DL-151)."""
    from dsl41.runner_adapters import FileWatcherAdapter

    values: dict[str, object] = dict((base or RuntimeProfile()).model_dump())
    from dsl41.runtime_policy import policy_values

    values.update(policy_values((declared or base or RuntimeProfile()).model_dump()))
    values["job_env"] = dict((declared or base or RuntimeProfile()).job_env)
    if declared is not None:
        values["as_machine"] = declared.as_machine
        values["machine_policy"] = declared.machine_policy
    if scheduler is not None:
        values["default_tz"] = scheduler.default_tz or "UTC"
        values["tz_aliases"] = dict(scheduler.tz_aliases)
    switches = dict((declared or base or RuntimeProfile()).semantics)
    if scheduler is not None:
        for name in SCHEDULER_SWITCHES:
            switches[name] = scheduler.semantics.value(name)
    fw = adapters.get("FW")
    if isinstance(fw, FileWatcherAdapter):
        values["fw_default_interval_us"] = to_us(float(fw.default_interval_s))
    # the adapter decides FW completeness, not the profile (DL-258): a wired adapter's switches
    # are read back like the scheduler's
    for name in ADAPTER_SWITCHES:
        wired = adapter_switch(adapters, name)
        if wired is not None:
            switches[name] = wired
    values["semantics"] = check_overrides(switches)
    return RuntimeProfile.model_validate(values)


@dataclass
class Wiring:
    """The components a `RuntimeProfile` and the engine settings say an incarnation runs
    with."""

    adapters: dict[str, JobAdapter]
    scheduler: Scheduler
    #: the process's statechart executor (statechart-engine ss11); the caller hands the same one
    #: to `start_run` or `resume_run`, so a process with an engine has one executor
    machines: Executor = field(default_factory=Executor)


def wire_from_profile(
    catalog: CatalogIR,
    profile: RuntimeProfile,
    *,
    start: datetime,
    settings: EngineSettings | None = None,
) -> Wiring:
    """Build the adapters and the scheduler from `profile` and `settings`, with the scheduler
    started at `start`. This function reads no clock (DL-145). The one place a real run's
    components are constructed (DL-137)."""
    from dsl41.runner_adapters import FileWatcherAdapter, LocalCommandAdapter

    settings = settings or EngineSettings()
    adapters = {
        "CMD": LocalCommandAdapter(grace_seconds=settings.grace_term_s),
        "FW": FileWatcherAdapter(
            default_interval_s=max(1, round(profile.fw_default_interval_us / 1_000_000)),
            existence=switches_of(profile).fw_existence,
        ),
    }
    scheduler = Scheduler(
        catalog,
        start=start,
        default_tz=profile.default_tz,
        # the profile cannot spell "no map": an absent `--timezone-map` is an empty table on it,
        # and passing that dict on would drop SEM-35's unique-city default for every per-job
        # zone. `tz_aliases_of` owns that question (DL-163, DL-151)
        tz_aliases=tz_aliases_of(profile),
        semantics=switches_of(profile),
    )
    return Wiring(adapters=cast("dict[str, JobAdapter]", adapters), scheduler=scheduler)


def arm_archive(engine: Engine, run_root: Path, settings: EngineSettings) -> None:
    """Give `engine` its archive worker under `settings` (DL-545): none with `archive_days`
    0 or an engine with no store file, which prune as DL-543 does. The worker's thread starts
    at the first snapshot round, and `Engine.shutdown` stops it within its deadline."""
    path = settings.archive_file(run_root)
    journal = engine.journal
    if path is None or journal is None or journal.path is None:
        return
    engine.archive = ArchiveWorker(
        journal.path,
        path,
        root=journal.store.meta(),
        days=settings.archive_days,
        step=runner.PRUNE_STEP,
        now=engine.clock.now,
        report=engine.archive_report,
    )


def _require_scheduler(catalog: CatalogIR, scheduler: Scheduler | None, where: str) -> None:
    """A catalog that schedules jobs needs a scheduler wired, and the right one (DL-130):
    without one scheduled execution stops, and one built over another catalog fires another
    estate's plans."""
    if scheduler is not None:
        if scheduler.catalog_hash != catalog_hash_v2(catalog):
            raise EngineError(
                f"the {where}'s scheduler was built over a different catalog --"
                " its plans are not this estate's (period-model ss2.1)"
            )
        return
    scheduled = sorted(
        name
        for name, job in catalog.jobs.items()
        if job.schedule is not None
        and (
            job.schedule.start_times
            or job.schedule.start_mins
            or job.schedule.run_calendar is not None
        )
    )
    if scheduled:
        raise EngineError(
            f"this catalog schedules {len(scheduled)} job(s) ({scheduled[0]}, ...)"
            f" and the {where} wired no scheduler -- scheduled execution would"
            " silently stop (period-model ss2.1)"
        )


def _require_adapters(catalog: CatalogIR, adapters: Mapping[str, JobAdapter], where: str) -> None:
    """Every executable job type must have an adapter wired (DL-130), or a job of that type
    reaches RUNNING with no process behind it."""
    required = sorted(
        {job.job_type for job in catalog.jobs.values() if job.job_type != "BOX"} - set(adapters)
    )
    if required:
        raise EngineError(
            f"this catalog runs job type(s) {', '.join(required)} and the {where}"
            " wired no adapter for them -- their jobs would run with no process"
            " behind them (period-model ss2.1)"
        )


def _clock_domain(clock: Clock) -> str:
    return "virtual" if clock.virtual else "real"


def refuse_old_root(run_root: Path) -> None:
    """A 1.x run root is refused by name: 2.0.0 reads `engine.db` only."""
    if (run_root / "journal.jsonl").exists() or (run_root / "wal").is_dir():
        raise EngineError(
            f"{run_root}: a 1.x run root (journal.jsonl or wal/): 2.0.0 runs from"
            f" {STORE_NAME} only, and a 1.x root cannot be resumed; pick a fresh run root"
        )


def _check_runtime_variables(
    catalog: CatalogIR, profile: RuntimeProfile, clock: Clock, *, hook_configured: bool = False
) -> None:
    """Reject unavailable pre-profile paths before startup effects (DL-447)."""
    from dsl41.runner_preflight import execution_policy_preflight, runtime_variable_preflight

    if not clock.virtual:
        items = execution_policy_preflight(
            catalog,
            job_profile=profile.job_profile,
            job_shell=profile.job_shell,
            std_file_mode=profile.std_file_mode,
            hook_configured=hook_configured,
        ) + runtime_variable_preflight(
            catalog,
            job_env=profile.job_env,
            set_job_attribute_environmentals=profile.set_job_attribute_environmentals,
        )
        errors = [item for item in items if item.severity == "ERROR"]
        if errors:
            raise EngineError(
                "; ".join(f"preflight ERROR [{item.code}]: {item.message}" for item in errors)
            )


def _load_active_configuration(store: Store, revision: int, *, where: str) -> Configuration:
    from dsl41.runner_config import CapturedLoweringError

    try:
        return load_configuration(store, revision, where=where)
    except CapturedLoweringError as exc:
        raise EngineError(f"restart-lowering: configuration revision {revision}: {exc}") from exc


def check_restart_preflight(
    catalog: CatalogIR,
    profile: RuntimeProfile,
    clock: Clock,
    *,
    revision: int,
    hook_configured: bool = False,
    lint_ignore: Iterable[str] = (),
) -> list[PreflightItem]:
    """Validate execution of active and pending catalogs before recovery effects. A restart
    reports active warnings without applying lint refusal policy (DL-466)."""
    from dsl41.runner_preflight import preflight
    from dsl41.lint import LintReport, rule_known_unsupported

    if clock.virtual:
        return []
    known = LintReport(violations=rule_known_unsupported(catalog)).suppress(lint_ignore)
    items = preflight(
        catalog,
        as_machine=frozenset(profile.as_machine),
        machine_policy=profile.machine_policy,
        start=clock.now(),
        default_tz=profile.default_tz,
        tz_aliases=tz_aliases_of(profile),
        semantics=switches_of(profile),
        job_env=profile.job_env,
        job_profile=profile.job_profile,
        job_shell=profile.job_shell,
        std_file_mode=profile.std_file_mode,
        hook_configured=hook_configured,
        set_job_attribute_environmentals=profile.set_job_attribute_environmentals,
        known_unsupported=known.violations,
    )
    errors = [item for item in items if item.severity == "ERROR"]
    if errors:
        raise EngineError(
            f"restart-preflight: configuration revision {revision}: "
            + "; ".join(f"[{item.code}] job {item.job}: {item.message}" for item in errors)
        )
    return [item for item in items if item.severity == "WARN"]


def start_run(
    catalog: CatalogIR,
    run_root: Path | None,
    *,
    clock: Clock,
    adapters: Mapping[str, JobAdapter],
    scheduler: Scheduler | None = None,
    hold_open: bool = False,
    lock: LeaderLock | None = None,
    launched: RuntimeProfile | None = None,
    non_idempotent: Mapping[str, str] | None = None,
    machines: Executor | None = None,
    settings: EngineSettings | None = None,
    source_capture: Mapping[str, str] | None = None,
    hook_configured: bool = False,
) -> Engine:
    """Genesis: a new store with configuration rev 1, and an Engine over it.

    With a run root: take its lock, refuse a used root, create `runs/`, `plans/` and
    `engine.db`, write the configuration and `engine started`. Without one (a rehearsal), the
    same records go to a `MemoryStore`. `launched` is the launch's profile; the wired
    components are read back over it. A failure releases a lock this call took; a lock the
    caller supplied stays the caller's to release (DL-581)."""
    if run_root is None:
        return _genesis(
            catalog,
            None,
            None,
            clock=clock,
            adapters=adapters,
            scheduler=scheduler,
            hold_open=hold_open,
            launched=launched,
            non_idempotent=non_idempotent,
            machines=machines,
            settings=settings,
            source_capture=source_capture,
            hook_configured=hook_configured,
        )
    owned = lock is None
    lock = lock or acquire_run_root(run_root)
    try:
        refuse_old_root(run_root)
        if (run_root / STORE_NAME).exists():
            raise EngineError(
                f"{run_root / STORE_NAME} already exists: a new run needs a fresh run root, and"
                " `dsl41 run` on this one continues the run it records"
            )
        # the store holds every control input and job output lands beside it: owner-only by
        # explicit mode, not by umask
        os.chmod(run_root, 0o700)
        return _genesis(
            catalog,
            run_root,
            lock,
            clock=clock,
            adapters=adapters,
            scheduler=scheduler,
            hold_open=hold_open,
            launched=launched,
            non_idempotent=non_idempotent,
            machines=machines,
            settings=settings,
            source_capture=source_capture,
            hook_configured=hook_configured,
        )
    except BaseException:
        if owned:
            lock.release()
        raise


def _genesis(
    catalog: CatalogIR,
    run_root: Path | None,
    lock: LeaderLock | None,
    *,
    clock: Clock,
    adapters: Mapping[str, JobAdapter],
    scheduler: Scheduler | None,
    hold_open: bool,
    launched: RuntimeProfile | None,
    non_idempotent: Mapping[str, str] | None,
    machines: Executor | None,
    settings: EngineSettings | None,
    source_capture: Mapping[str, str] | None = None,
    hook_configured: bool = False,
) -> Engine:
    at = clock.now()
    _require_adapters(catalog, adapters, "genesis")
    _require_scheduler(catalog, scheduler, "genesis")
    profile = _derive_runtime_profile(scheduler, adapters, base=launched, declared=launched)
    _check_runtime_variables(catalog, profile, clock, hook_configured=hook_configured)
    drift = [] if launched is None else profile_drift(profile, launched)
    if drift:
        # the record must describe the machine that runs: a launch profile the wiring
        # disagrees with is refused before anything is durable
        raise EngineError(
            f"the launch profile disagrees with the engine's wiring on {', '.join(drift)}"
            " (period-model ss2.1)"
        )
    configuration = Configuration(
        catalog=catalog,
        profile=profile,
        non_idempotent=dict(non_idempotent or {}),
        source_capture=dict(source_capture or {}),
    )
    identity = {
        "state_version": str(STATE_MACHINE_VERSION),
        "baseline_id": str(uuid.uuid4()),
        "clock_domain": _clock_domain(clock),
        # the run root's identity, the first half of every process cookie (spec-restart §3)
        "root_id": uuid.uuid4().hex,
    }
    store: Store
    path: Path | None = None
    if run_root is None:
        from dsl41.runner_store import MemoryStore

        store = MemoryStore(identity=identity)
    else:
        for name in ("runs", "plans"):
            (run_root / name).mkdir(exist_ok=True)
        path = run_root / STORE_NAME
        store = SqliteStore(path, created_at=at, identity=identity)
        os.chmod(path, 0o600)
    journal = Journal(store, lock=lock, path=path, writable=False)
    instance = uuid.uuid4().hex  # this engine start's token, recorded in `engine started`
    try:
        _begin_start(journal, where=str(path or "the rehearsal store"))
        rev = store.put_config(configuration.to_bytes(), configuration.digest())
        journal.append(_config_applied(rev, configuration, journal, at))
        journal.engine("started", at, config_rev=rev, instance=instance)
        if lock is not None:
            lock.note(at=at)
    except BaseException:
        with contextlib.suppress(Exception):
            journal.detach()
        raise
    engine = Engine(
        catalog,
        clock=clock,
        adapters=adapters,
        journal=journal,
        run_root=run_root,
        scheduler=scheduler,
        hold_open=hold_open,
        profile=profile,
        fence=lock,
        semantics=switches_of(profile),
        machines=machines,
        settings=settings,
    )
    engine.config_rev = engine.trace_rev = rev
    engine.source_capture = dict(configuration.source_capture)
    engine.instance = instance
    engine.marked = frozenset(configuration.non_idempotent)
    engine.decisions.fallback = _decision_lookup(store)
    engine.lifecycle.replay_done()  # genesis has nothing to replay
    engine.started.set()  # genesis recorded `engine started` above
    return engine


def _begin_start(journal: Journal, *, where: str) -> None:
    """The start's transition steps (`runner_transitions.begin`, DL-536) and the history
    index's (DL-539). The transition rows claim only what this build committed, under a new
    history. The journal becomes writable here and nowhere else: once the history's row is
    committed, so this start appends nothing before it, its failed start's
    `shutdown_during_startup` included; a start that cannot commit the row fails (DL-553)."""
    journal.transitions_declined, journal.history = begin_transitions(journal.store, where=where)
    journal.writable = True
    journal.history_declined = settle_history(journal.store, where=where)


def _config_applied(
    rev: int, configuration: Configuration, journal: Journal, at: datetime
) -> Record:
    """The `config` record of an applied rev: what the wire's `segment` carries."""
    return Record(
        at,
        "config",
        None,
        None,
        {
            "event": "applied",
            "rev": rev,
            "at": at.isoformat(),
            "catalog_hash": configuration.catalog_hash,
            "runtime_hash": configuration.runtime_hash,
            "state_machine_version": STATE_MACHINE_VERSION,
            "baseline_id": journal.baseline_id,
            "clock_domain": journal.clock_domain,
        },
    )


def _decision_lookup(store: Store) -> Any:
    """The decision index's fallback over the store: a request id's decision and the
    fingerprint it was admitted under, for decisions a snapshot covers (`Store.find_request`)."""
    from dsl41.runner_admission import ApplyResult, RequestCollision

    def lookup(request_id: str) -> tuple[ApplyResult, str] | None:
        # a `decision` record carries a request id in the store's unique column, and so does an
        # update's `config intent`: an input under an update's id reuses it (spec-reload)
        record = store.find_request(request_id)
        if record is None:
            return None
        if record.kind != "decision":
            raise RequestCollision(
                f"request_id {request_id!r} was admitted for an update: reuse an id only for"
                " an exact retry"
            )
        body = record.payload
        result = ApplyResult(
            index=int(body["index"]),
            request_id=str(body["request_id"]),
            decision=body["decision"],
            reason=body.get("reason"),
            code=body.get("code"),
            revisions=dict(body.get("revisions") or {}),
        )
        return result, str(body["fingerprint"])

    return lookup


async def resume_run(
    catalog: CatalogIR,
    run_root: Path,
    *,
    clock: Clock,
    adapters: Mapping[str, JobAdapter],
    scheduler: Scheduler | None = None,
    hold_open: bool = False,
    grace_seconds: float | None = None,
    lock: LeaderLock | None = None,
    declared: RuntimeProfile | None = None,
    machines: Executor | None = None,
    settings: EngineSettings | None = None,
    stored_sources: bool = False,
    hook_configured: bool = False,
    preflight_warnings: list[PreflightItem] | None = None,
    lint_ignore: Iterable[str] = (),
) -> Engine:
    """Restart (module docstring). `grace_seconds`, when given, is the TERM grace for this
    incarnation over the settings' `grace_term_s`. Returns an Engine with the catch-up's steps queued; the
    caller runs the loop, which takes them and lifts the barrier. Nothing here awaits a
    wrapper, a spool or a record; it awaits the start-up function, whose one wait is the grace
    of what carries this run root's marker (spec-restart §3, DL-433, DL-580).

    A refused restart holds nothing: every task it started is cancelled and collected, the store
    is closed with `shutdown_during_startup` recorded when it was opened and the start's history
    row committed (DL-553), and a lock this call took is released last; a lock the caller
    supplied stays the caller's to release (DL-581)."""
    if grace_seconds is not None:
        settings = (settings or EngineSettings()).overridden(grace_term_s=grace_seconds)
    # acquire first (S6a, DL-99): a mutex taken after the first read or side effect is not a
    # mutex
    owned = lock is None
    lock = lock or acquire_run_root(run_root)
    journals: list[Journal] = []
    engines: list[Engine] = []
    inspections = contextlib.ExitStack()
    try:
        engine = await _resume_under_lock(
            catalog,
            run_root,
            lock,
            journals=journals,
            engines=engines,
            clock=clock,
            adapters=adapters,
            scheduler=scheduler,
            hold_open=hold_open,
            declared=declared,
            machines=machines,
            settings=settings,
            stored_sources=stored_sources,
            hook_configured=hook_configured,
            preflight_warnings=preflight_warnings,
            lint_ignore=lint_ignore,
            inspections=inspections,
        )
    except BaseException:
        for engine in engines:
            # never mask the refusal with the shutdown's own error
            with contextlib.suppress(Exception):
                await engine.shutdown()
        for journal in journals:
            if journal.writable:
                restored = next((e for e in engines if e.journal is journal), None)
                assert restored is not None, "a writable restart journal has its engine"
                with contextlib.suppress(Exception):
                    journal.engine("shutdown_during_startup", restored.now_present())
            with contextlib.suppress(Exception):
                journal.detach()
        if owned:
            lock.release()
        raise
    finally:
        best_effort("the restart's inspection close", inspections.close)
    return engine


async def _resume_under_lock(
    catalog: CatalogIR,
    run_root: Path,
    lock: LeaderLock | None,
    *,
    clock: Clock,
    adapters: Mapping[str, JobAdapter],
    scheduler: Scheduler | None,
    hold_open: bool,
    declared: RuntimeProfile | None,
    journals: list[Journal],
    engines: list[Engine],
    machines: Executor | None,
    settings: EngineSettings | None,
    inspections: contextlib.ExitStack,
    stored_sources: bool = False,
    validate_only: bool = False,
    hook_configured: bool = False,
    preflight_warnings: list[PreflightItem] | None = None,
    lint_ignore: Iterable[str] = (),
) -> Engine:
    """DL-433: validate a private copy; activate only under the canonical lock."""
    refuse_old_root(run_root)
    path = run_root / STORE_NAME
    if not path.exists():
        raise EngineError(
            f"{run_root}: no {STORE_NAME} to resume: `dsl41 run` starts a new run in this root"
        )
    try:
        store = inspections.enter_context(_inspect_store(path))
    except StoreError as exc:
        raise EngineError(f"{path}: {exc}") from exc
    meta = store.meta()
    try:
        _check_state_version(meta, path)
        _check_root_id(meta, path)
        _check_journaled(store, path)
        # the authoritative state, decoded and checked before anything is activated (DL-585)
        stored = _read_stored(store, path)
        snapshot, tail, first, rev = stored.snapshot, stored.tail, stored.first, stored.rev
        configurations = _configurations(store, tail, first, rev, path)
        start, configuration = configurations[first], configurations[rev]
        opened_update = None
        if tail.open.update is not None:
            from dsl41.runner_update import reopen_plan

            # the plan of the update in STOPPING, read once (DL-432, DL-585)
            opened_update = reopen_plan(
                run_root, str(tail.open.update["token"]), configuration=configuration
            )
        if tail.open.update is not None:
            _check_stopping(tail.open.update, tail, configuration.catalog, rev, str(path))
        evidence = _held_evidence(snapshot, tail.records)
        changes = _watch_changes(store, tail, stored.after, configuration.catalog, str(path))
    except BaseException:
        best_effort("the inspected store's close", store.close)
        raise
    journal = Journal(
        store,
        lock=lock,
        path=path,
        open_table=tail.open,
        position=tail.position,
        # nothing is written until every refusal has had its chance and the history's row is
        # committed (`_begin_start`, DL-553)
        writable=False,
    )
    journals.append(journal)
    if stored_sources:
        profile = _check_configuration(
            configuration, catalog, scheduler, adapters, declared, host_settings=True
        )
    elif rev == stored.genesis and journal.open.update is None:
        profile = _check_configuration(configuration, catalog, scheduler, adapters, declared)
    else:
        # the store's configuration rows are the record; the estate given must be the one the
        # engine runs once step 4 is done (spec-reload, DL-424)
        profile, scheduler, adapters = _check_updated(
            configuration,
            rev,
            catalog,
            opened_update,
            scheduler,
            adapters,
            declared,
            clock,
        )
        catalog = configuration.catalog
    _check_clock_domain(meta, clock)
    active_warnings = check_restart_preflight(
        configuration.catalog,
        profile,
        clock,
        revision=rev,
        hook_configured=hook_configured,
        lint_ignore=lint_ignore,
    )
    if opened_update is not None:
        from dsl41.runner_update import profile_for

        from dsl41.runtime_policy import policy_values

        candidate_profile = RuntimeProfile.model_validate(
            {
                **profile_for(opened_update.estate.settings, profile).model_dump(),
                **policy_values(opened_update.estate.settings),
            }
        )
        check_restart_preflight(
            opened_update.estate.catalog,
            candidate_profile,
            clock,
            revision=rev + 1,
            hook_configured=hook_configured,
        )
    _require_adapters(catalog, adapters, "resume")
    _require_scheduler(catalog, scheduler, "resume")
    last_at = journal.position.last_at
    latest_at = stored.latest_at if not clock.virtual else None
    # `_read_stored` refuses a store whose records and snapshot leave no instant
    assert last_at is not None
    engine = Engine(
        catalog,
        clock=clock,
        adapters=adapters,
        journal=journal,
        run_root=run_root,
        scheduler=scheduler,
        hold_open=hold_open,
        profile=profile,
        fence=lock,
        semantics=switches_of(profile),
        machines=machines,
        settings=settings,
    )
    engines.append(engine)
    engine.config_rev = rev
    engine.source_capture = dict(configuration.source_capture)
    engine.trace_rev = first  # the trace starts at the snapshot, or at genesis
    engine.marked = frozenset(configuration.non_idempotent)
    engine.resume_at = last_at
    wires = tail.wires
    replay = _replay_into_engine(engine, wires, snapshot, start, configurations)
    engine.unended = replay.unended
    if not clock.virtual:
        engine.frontiers = engine.frontiers.model_copy(
            update={"at": max(engine.frontiers.at or last_at, last_at)}
        )
        engine._now_given = max(last_at, latest_at or last_at)
        wall = clock.now()
        engine._note_clock_step(wall, engine.now_admitted(remember=False, wall=wall))
    if validate_only:
        return engine
    if preflight_warnings is not None:
        preflight_warnings.extend(active_warnings)
    assert lock is not None
    # DL-433: replay and every refusal precede the first write to the restored root.
    journal.store = SqliteStore(path)
    engine.decisions.fallback = _decision_lookup(journal.store)
    os.chmod(run_root, 0o700)
    # every refusal has had its chance (spec-restart §1); the steps write only the transition
    # and history-index tables, and a failed tidying step leaves the start alone (DL-536)
    _begin_start(journal, where=str(path))
    lock.note(at=clock.now())
    for job, rt in engine.oracle.store.job.items():
        if rt.run_number:
            engine._dispatched[job] = rt.run_number
    engine.evidence = evidence
    for job, seq in changes.items():
        engine.note_changed(seq, [job])
    # the fold: every open attempt instantiated before the loop's first step, then the start-up
    # function, then the catch-up's steps in seq order and the owed work after them (§§2-6)
    stopping = _interrupted_drain(tail.records) or frozenset()
    steps = _adopt_open_attempts(engine, stopping, last_at)
    found = await engine.stops.startup_scan()
    for step in steps:
        engine.catch_up(partial(step, found))
    engine.catch_up(partial(_owed, engine, wires, replay.ended, last_at))
    if journal.open.update is not None:  # the update in STOPPING, its filter holding
        # Startup validates every open update's plan before adopting attempts (DL-432).
        assert opened_update is not None
        engine.update.resume(journal.open.update, opened=opened_update)
    # the scheduler re-anchors now, so no tick missed while down fires late; the barrier
    # records the drops with `engine started` once the catch-up is done (§6, item 4)
    missed: list[tuple[Event, str]] = []
    if scheduler is not None and journal.position.frontier is not None:
        sweep_upto, missed = _missed_ticks(engine, journal.position)
        # Engine records count as durable observations too (DL-476).
        durable_at = max((record.at_utc for _, record in tail.records), default=last_at)
        for line in _missed_start_lines(durable_at, sweep_upto, missed, engine.oracle.store.job):
            best_effort_report(line)
    engine.recovery = lambda: _record_start(engine, tail.records, missed)
    return engine


@contextlib.contextmanager
def _inspect_store(path: Path) -> Iterator[SqliteStore]:
    """DL-433: inspect a stopped store without SQLite writing its sidecars.

    Immutable SQLite opens can omit WAL commits. A private copy keeps those
    commits and confines reader-created WAL/SHM files to the inspection.
    """
    evidence = path
    try:
        with tempfile.TemporaryDirectory(prefix="dsl41-inspect-") as directory:
            copied = Path(directory) / path.name
            shutil.copyfile(path, copied)
            for suffix in ("-wal", "-shm", "-journal"):
                evidence = path.with_name(path.name + suffix)
                try:
                    shutil.copyfile(evidence, copied.with_name(copied.name + suffix))
                except FileNotFoundError:
                    if evidence.is_symlink():
                        raise
            evidence = path
            with contextlib.closing(SqliteStore(copied, read_only=True)) as store:
                yield store
    except OSError as exc:
        raise EngineError(f"{evidence}: cannot inspect stopped store: {exc}") from exc


async def validate_resume(
    catalog: CatalogIR,
    run_root: Path,
    *,
    clock: Clock,
    adapters: Mapping[str, JobAdapter],
    scheduler: Scheduler | None,
    declared: RuntimeProfile,
    machines: Executor | None,
    settings: EngineSettings,
    stored_sources: bool,
    hook_configured: bool = False,
) -> None:
    """DL-433: validate before creating an absent lock; publish nothing.

    The caller repeats validation under the canonical lock before any effect.
    A lock appearing during this optimistic read invalidates a failed reading.
    """
    journals: list[Journal] = []
    engines: list[Engine] = []
    with contextlib.ExitStack() as inspections:
        try:
            await _resume_under_lock(
                catalog,
                run_root,
                None,
                clock=clock,
                adapters=adapters,
                scheduler=scheduler,
                hold_open=True,
                declared=declared,
                journals=journals,
                engines=engines,
                machines=machines,
                settings=settings,
                inspections=inspections,
                stored_sources=stored_sources,
                validate_only=True,
                hook_configured=hook_configured,
            )
        finally:
            for engine in engines:
                await engine.shutdown()
            for journal in journals:
                journal.detach()


def active_configuration(
    run_root: Path, *, locked: bool = False, check_lowering: bool = False
) -> Configuration:
    """Read the last applied configuration, excluding an uncommitted row (DL-437)."""
    path = run_root / STORE_NAME
    try:
        opening = (
            _inspect_store(path)
            if locked
            else contextlib.closing(SqliteStore(path, read_only=True))
        )
        with opening as store:
            _check_state_version(store.meta(), path)
            _check_root_id(store.meta(), path)
            _check_journaled(store, path)
            rev = _read_stored(store, path).rev
            configuration = (
                _load_active_configuration(store, rev, where=str(path))
                if check_lowering
                else load_configuration(store, rev, where=str(path))
            )
            return configuration
    except StoreError as exc:
        raise EngineError(f"{path}: {exc}") from exc


@dataclass(frozen=True)
class _Stored:
    """What a start reads of a store's records, decoded and checked (`_read_stored`)."""

    snapshot: Snapshot | None
    #: the records after the snapshot, folded over its open table and position
    tail: Tail
    #: the snapshot's seq, 0 with none
    after: int
    #: the configuration rev the records open with, and the one the last `config applied` left
    first: int
    rev: int
    #: the rev of the store's first retained record when it applies one, else 1 (`first_rev`)
    genesis: int
    #: the newest record's instant
    latest_at: datetime | None


def _read_stored(store: Store, path: Path) -> _Stored:
    """The authoritative records a start reads (DL-585): the latest snapshot, checked as it is
    decoded (`read_snapshot`), and every record after it, read through the append's prepare
    (`read_tail`); then the store's first retained record and its newest instant. A value that
    does not read is refused as `StoredStateRefused`, naming the file, the record and the
    field, before the start activates anything; a fault of the store's I/O leaves as itself."""
    where = str(path)
    snapshot = read_snapshot(store, where=where)
    after = snapshot.seq if snapshot is not None else 0
    tail = read_tail(
        store,
        after,
        where=where,
        open_table=None if snapshot is None else snapshot.open,
        position=None if snapshot is None else snapshot.position,
    )
    if tail.position.last_at is None:
        # a clean stop's snapshot is followed by its marker alone, which gives no instant
        what = "journal" if snapshot is None else f"snapshot at seq {snapshot.seq}"
        fault = ValueError("position last_at is null, and no record after it gives an instant")
        raise StoredStateRefused(where, what, fault)
    try:
        # with no snapshot the first record is the tail's, whose check has passed
        genesis = first_rev(store)
        latest_at = store.latest_at()
    except CONTENT_FAULTS as exc:
        raise StoredStateRefused(where, "store's first or newest record", exc) from exc
    first = snapshot.config_rev if snapshot is not None else genesis
    return _Stored(
        snapshot,
        tail,
        after,
        first,
        _applied_rev(tail.records, first),
        genesis,
        latest_at,
    )


def _check_state_version(meta: Mapping[str, str], path: Path) -> None:
    """Step 2: the store's state version is this binary's, named both ways when it is not."""
    found = meta.get("state_version")
    if found != str(STATE_MACHINE_VERSION):
        raise EngineError(
            f"{path}: state version {found}, this binary runs {STATE_MACHINE_VERSION}: cannot"
            " resume; root unchanged. Run the release that wrote it, or start a fresh run root."
            " Drain and snapshot do not convert state (DL-424)"
        )


def _check_root_id(meta: Mapping[str, str], path: Path) -> None:
    """The store names its run root: every process cookie starts with it (spec-restart §3)."""
    if not meta.get("root_id"):
        raise EngineError(
            f"{path}: the store has no root_id, which every process cookie names: start a fresh"
            " run root (spec-restart, DL-433)"
        )


def _check_journaled(store: Store, path: Path) -> None:
    """A store that never held a journal record is a first start that did not finish: refused
    before anything is written. The sequence high-water mark stays after a prune (DL-504)."""
    if store.last_seq() == 0:
        raise EngineError(
            f"{path}: the store holds no journal record: the first start of this run root did"
            f" not finish. If this root has never run a job, remove {path.name} with its -wal and"
            " -shm files and start again; otherwise restore the store (DL-504)"
        )


def _check_clock_domain(meta: Mapping[str, str], clock: Clock) -> None:
    """A real run and a rehearsal are not one record: the clock is the store's domain."""
    domain = _clock_domain(clock)
    if meta.get("clock_domain") != domain:
        raise EngineError(
            f"clock-domain mismatch: the store is {meta.get('clock_domain')!r},"
            f" the restart clock is {domain!r}"
        )


def _check_configuration(
    configuration: Configuration,
    catalog: CatalogIR,
    scheduler: Scheduler | None,
    adapters: Mapping[str, JobAdapter],
    declared: RuntimeProfile | None,
    *,
    host_settings: bool = False,
) -> RuntimeProfile:
    """Require the applied catalog and interpretation; main-config host settings may vary
    for this incarnation only (DL-437). Legacy launches require the whole profile (ss7)."""
    if configuration.catalog_hash != catalog_hash_v2(catalog):
        raise EngineError(
            "catalog hash mismatch: the estate changed since this store was written;"
            " start a fresh run root (no silent semantic drift, ss7)"
        )
    expected = configuration.profile
    if declared is not None:
        expected = expected.model_copy(update={"kill_signals": declared.kill_signals})
    if host_settings and declared is not None:
        expected = with_host_settings(expected, declared.as_machine, declared.machine_policy)
    derived = _derive_runtime_profile(scheduler, adapters, base=expected, declared=declared)
    drift = profile_drift(derived, expected)
    if drift:
        raise EngineError(
            f"runtime-profile mismatch on {', '.join(drift)}: the store runs another"
            " profile; start a fresh run root"
        )
    return expected


def _applied_rev(tail: list[tuple[int, Record]], first: int) -> int:
    """The configuration rev the last `config applied` of the tail names, else `first`."""
    rev = first
    for _, record in tail:
        if record.kind == "config" and record.payload.get("event") == "applied":
            rev = int(record.payload["rev"])
    return rev


def _check_updated(
    configuration: Configuration,
    rev: int,
    launched: CatalogIR,
    opened: OpenedPlan | None,
    scheduler: Scheduler | None,
    adapters: Mapping[str, JobAdapter],
    declared: RuntimeProfile | None,
    clock: Clock,
) -> tuple[RuntimeProfile, Scheduler | None, dict[str, JobAdapter]]:
    """A restart of a run root an update touched runs the store's last applied configuration,
    never the estate's files (DL-424). The estate the launch names must be the one the engine
    runs once the resumed update applies: the open update's candidate (`opened`, its stored
    plan), else the applied catalog,
    compared job by job under the settings the launch declares (`reload_diff.diff`), so a file
    path or a comment does not count and a definition or a setting does. The launch's wiring
    takes the exact path's runtime-profile check against that estate's profile (the machine
    identity and policy, the FW window, the zone, the map and the switches), so a changed
    value is refused by name as it is on a root no update touched. The scheduler is built
    afresh over the configuration and the adapters are refit to its switches, so the engine
    runs one profile; step 4 then replaces them as the update does.

    Returns the profile, the scheduler and the adapters the engine runs."""
    from dsl41.reload_diff import diff
    from dsl41.runner_update import profile_for, settings_of

    profile = configuration.profile
    if declared is not None:
        profile = profile.model_copy(update={"kill_signals": declared.kill_signals})
    target, target_settings = configuration.catalog, settings_of(profile, configuration.catalog)
    if opened is not None:
        target, target_settings = opened.estate.catalog, dict(opened.estate.settings)
    given = target_settings if declared is None else settings_of(declared, launched)
    # a restart runs exactly the stored estate: a seed-only edit counts as a change (DL-533)
    moved = diff(target, launched, target_settings, given, seed_rule=False)
    if moved.added or moved.removed or moved.changed:
        raise EngineError(
            "catalog hash mismatch: the estate changed since this store was written"
            f" (configuration rev {rev}): reread and update once the engine runs, or launch"
            " with the estate it runs (no silent semantic drift, ss7)"
        )
    expected = profile_for(target_settings, profile)
    expected = expected.model_copy(update={"kill_signals": profile.kill_signals})
    derived = _derive_runtime_profile(scheduler, adapters, base=expected, declared=declared)
    drift = profile_drift(derived, expected)
    if drift:
        raise EngineError(
            f"runtime-profile mismatch on {', '.join(drift)}: the store runs another"
            " profile; start a fresh run root"
        )
    wired = refit_adapters(adapters, switches_of(profile))
    if scheduler is not None:
        # the launch wired it from its own estate; a restart re-anchors it at the durable
        # frontier anyway (the time jump), so it is built afresh over the configuration
        scheduler = Scheduler(
            configuration.catalog,
            start=clock.now(),
            default_tz=profile.default_tz,
            tz_aliases=tz_aliases_of(profile),
            semantics=switches_of(profile),
        )
    return profile, scheduler, wired


def _replay_into_engine(
    engine: Engine,
    wires: list[dict[str, Any]],
    snapshot: Any,
    start: Configuration,
    configurations: Mapping[int, Configuration],
) -> Any:
    """Step 3: restore the snapshot's rows under the configuration they were taken under,
    replay the tail's inputs, swapping to each configuration an update applied where its
    `segment` stands, and install the log's position and decisions on the engine."""
    assert engine.journal is not None
    if snapshot is not None:
        engine.oracle = restore_oracle(
            start.catalog, snapshot.rows, **oracle_reading(start.profile)
        )
    elif start.catalog_hash != catalog_hash_v2(engine.oracle.catalog):
        engine.oracle = Oracle(start.catalog, **oracle_reading(start.profile))
    if snapshot is not None:
        engine.restored_runs = snapshot.runs
        engine.restored_seq = snapshot.seq
        engine.restored_rows = dict(snapshot.rows.jobs)
        # the trace a restart serves starts at its snapshot, and its first line says so
        since = snapshot.position.last_at
        assert since is not None  # a snapshot follows genesis's configuration record
        engine.oracle.mark(
            since,
            "RESTART",
            f"trace since the snapshot at {since.isoformat()}; `dsl41 runs` has the history",
        )
    try:
        replay = replay_inputs(
            engine.oracle,
            wires,
            machines=engine.machines,
            frontiers=snapshot.frontiers if snapshot is not None else None,
            rev=snapshot.config_rev if snapshot is not None else None,
            # every rev the tail applies, read and checked before the engine was built
            configs=configurations.__getitem__,
        )
    except ReplayFault as exc:
        # refuse, don't degrade: the same build raises at the same input on every restart
        raise EngineError(
            f"{engine.run_root}: resume stopped: {exc}. Deploy a build that fixes the fault,"
            " or roll back to the release that wrote this store",
            code=exc.code,
        ) from exc
    engine.frontiers = replay.frontiers
    engine.decisions = replay.decisions
    engine.decisions.fallback = _decision_lookup(engine.journal.store)
    return replay


# ---------------------------------------------------------------- the fold


def _watch_changes(
    store: Store, tail: Tail, after: int, catalog: CatalogIR, where: str
) -> dict[str, int]:
    """Each job of an open file watch with the seq of the last committed `config applied`
    record from its oldest dispatch on that names it changed, for `Engine.changed_since`
    (DL-566). Before the snapshot the store's `config` records alone are read, a chunk at a
    time, and each `config applied` through its check: one that does not read is refused by
    name before the start activates anything. No record of another kind is read, and only
    what the watches use is kept (DL-585). After it, the tail's records, already read.
    `catalog` is the applied one."""
    watches = [
        attempt
        for attempt in tail.open.attempts.values()
        if (job_ir := catalog.jobs.get(attempt.job)) is not None and job_ir.job_type == "FW"
    ]
    watched = {attempt.job for attempt in watches}
    latest: dict[str, int] = {}

    def note(seq: int, record: Record) -> None:
        if record.kind == "config" and record.payload.get("event") == "applied":
            latest.update((job, seq) for job in changed_jobs(record.payload) if job in watched)

    if not watches:
        return latest
    floor = min(attempt.seq for attempt in watches)
    try:
        for seq, record in store.read_kind("config", floor, after):
            try:
                if record.payload.get("event") == "applied":
                    check_record(record)
                note(seq, record)
            except CONTENT_FAULTS as exc:
                what = f"journal record at seq {seq} ({record.kind})"
                raise StoredStateRefused(where, what, exc) from exc
    except UnreadableRecord as exc:
        raise StoredStateRefused(where, f"journal record at seq {exc.seq}", exc) from exc
    for seq, record in tail.records:
        if seq > floor:
            note(seq, record)
    return latest


def _check_stopping(
    intent: Mapping[str, Any], tail: Tail, catalog: CatalogIR, rev: int, where: str
) -> None:
    """The update in STOPPING against what its resume reads with it (`EngineUpdate.resume`,
    DL-432): each stop entry's job is a job of the configuration the engine runs, and an entry
    that names an open attempt names the job and run that attempt's dispatch names. Refused by
    name before the start activates anything (DL-585)."""
    what = f"update in STOPPING (config intent at seq {intent['seq']})"
    for n, entry in enumerate(intent.get("stop", [])):
        job, run = entry["job"], entry["run_number"]
        held = tail.open.attempts.get(entry["attempt"])
        if job not in catalog.jobs:
            fault = ValueError(f"stop[{n}].job {job!r} is no job of configuration rev {rev}")
        elif held is not None and (held.job, held.run_number) != (job, run):
            fault = ValueError(
                f"stop[{n}] names {job}.{run} with attempt {entry['attempt']}, whose dispatch"
                f" names {held.job}.{held.run_number}"
            )
        else:
            continue
        raise StoredStateRefused(where, what, fault)


def _configurations(
    store: Store, tail: Tail, first: int, rev: int, path: Path
) -> dict[int, Configuration]:
    """Every configuration revision a restart reads, by rev: the one its records open with,
    each one the tail applies, and the active one; the first and the active with their
    lowering checked, as the engine runs them. Each is read against its digest
    (`load_configuration`), and the globals each `config applied` record seeds are ones its
    revision declares (DL-579). A revision or a name that does not read is refused by name
    before the engine is built (DL-585)."""
    where = str(path)
    applied = [
        (seq, record.payload)
        for seq, record in tail.records
        if record.kind == "config" and record.payload.get("event") == "applied"
    ]
    configurations = {
        number: (
            _load_active_configuration(store, number, where=where)
            if number in (first, rev)
            else load_configuration(store, number, where=where)
        )
        for number in sorted({first, rev} | {int(body["rev"]) for _, body in applied})
    }
    for seq, body in applied:
        try:
            check_seeded(body, configurations[int(body["rev"])])
        except ValueError as exc:
            raise StoredStateRefused(where, f"journal record at seq {seq} (config)", exc) from exc
    return configurations


def _adopt_open_attempts(
    engine: Engine, stopping: frozenset[str], last_at: datetime
) -> list[Callable[[Mapping[int, str]], None]]:
    """Every open attempt in seq order, before the loop's first step (spec-restart §2): a
    command attempt is instantiated in the attempt tier, in SPAWNING. Answers the catch-up step
    of each, in the same order: an observation, or a file watch taken up from its log. An
    attempt the engine left taking a stop keeps that stop: the cause the open table carries, or
    `engine_stop` for one an interrupted drain named (`stopping`, DL-426). The fold writes
    nothing."""
    assert engine.journal is not None
    table = engine.journal.open
    steps: list[Callable[[Mapping[int, str]], None]] = []
    for attempt in sorted(table.attempts.values(), key=lambda a: a.seq):
        job_ir = engine.oracle.catalog.jobs.get(attempt.job)
        if job_ir is not None and job_ir.job_type == "FW":
            steps.append(partial(_watch, engine, job_ir, attempt, last_at))
            continue
        engine.adopt_attempt(facts_of(attempt))
        stop = attempt.stop or (ENGINE_STOP if attempt.attempt in stopping else None)
        steps.append(partial(_observe, engine, attempt, stop))
    return steps


# ---------------------------------------------------------------- the catch-up's steps


def _spool_listing(spool: Path) -> str | None:
    """Why a spool directory cannot be listed, or None (a missing one is an empty spool)."""
    try:
        os.listdir(spool)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"spool unreadable: {exc.strerror or exc}"
    return None


def _watch_split(attempt: OpenAttempt) -> str | None:
    """Why a file watch's log does not read as this attempt's (DL-118, spec-restart §7), or
    None."""
    assert attempt.spool is not None
    try:
        watch = read_watch_log(Path(attempt.spool))
    except EngineError as exc:
        return str(exc)
    if watch is not None and watch.run_id != attempt.attempt:
        return (
            f"watch.jsonl reports run_id {watch.run_id!r} but the dispatch record bound"
            f" {attempt.attempt!r} (DL-118)"
        )
    return None


def _watch(
    engine: Engine, job_ir: JobIR, attempt: OpenAttempt, last_at: datetime, _found: object
) -> None:
    """One open file watch, as a catch-up step in seq order (spec-restart §2): taken up from its
    log, or quarantined when its log does not read as this attempt's (§7)."""
    split = _watch_split(attempt)
    if split is None:
        _resume_watch(engine, job_ir, attempt, last_at)
        return
    engine.adopt_attempt(facts_of(attempt), observed=False)
    engine.quarantine(attempt.attempt, split)


def _observe(
    engine: Engine, attempt: OpenAttempt, stop: str | None, found: Mapping[int, str]
) -> None:
    """One open attempt without an outcome, observed once (spec-restart §4): each spool file read
    once through the spool reader, with no wait (`read_spool_record`, DL-582), then
    `spawn_recorded` for a readable `spawn.json`, the recorded first stop before any status, so
    an exit the previous engine's stop caused is `stopped` (DL-426), and the end: the wrapper's
    readable status, or `engine_died` when there is no file. The live record path does the
    rest: the outcome and its plan; nothing is looked for after it (DL-576).

    The status decides, as while the engine runs: a readable status is the outcome whatever
    `spawn.json` is, and a refused `spawn.json` beside it costs the start time and the pid, one
    line in the log. A spool that cannot be listed, a refused status, or a refused `spawn.json`
    with no status quarantines the attempt, the note naming the command's pid from a readable
    `spawn.json` and the pids the start-up function found carrying its marker (`found`,
    spec-restart §7). Each dropped time field is one line in the log."""
    assert attempt.spool is not None
    run_id = attempt.attempt
    spool = Path(attempt.spool)
    facts = engine.attempt_facts(run_id)
    name = f"{facts.job}.{facts.run_number}.{facts.ordinal}"
    tier = engine.attempts
    listing = _spool_listing(spool)
    if listing is not None:
        _quarantine(engine, run_id, [listing], None, found)
        return
    spawn, status = (
        read_spool_record(
            spool, file, run_id=run_id, job=attempt.job, run_number=attempt.run_number
        )
        for file in (SPAWN_FILE, STATUS_FILE)
    )
    for line in spawn.lines(name):
        best_effort_report(line)
    if spawn.record is not None:
        tier.spawn_recorded(run_id, spawn.record, dropped=spawn.dropped_fields)
    if status.refused is not None or (spawn.refused is not None and status.record is None):
        refusals = [why for why in (spawn.refused, status.refused) if why is not None]
        _quarantine(engine, run_id, refusals, spawn.record, found)
        return
    if spawn.refused is not None:
        best_effort_report(spawn.refusal(name))
    if stop is not None:
        # the stop outlived the engine that sent it; this engine has no wrapper to tell
        tier.stop(run_id, stop)
    if status.record is None:
        tier.engine_died(run_id)
        return
    ended = tier.status_recorded(run_id, status.record, dropped=status.dropped_fields)
    for line in status.lines(name, None if ended is None else ended.kind):
        best_effort_report(line)


def _quarantine(
    engine: Engine,
    run_id: str,
    refusals: list[str],
    spawn: Mapping[str, Any] | None,
    found: Mapping[int, str],
) -> None:
    """Quarantine an attempt whose records do not read (spec-restart §7): the note is the
    refusals, the command pid a readable `spawn.json` names, and the pids the start-up function
    found carrying the attempt's marker."""
    note = "; ".join(refusals)
    if spawn is not None:
        note += f"; spawn.json names command pid {spawn['command_pid']}"
    pids = sorted(pid for pid, run in found.items() if run == run_id)
    named = " ".join(str(pid) for pid in pids)
    engine.quarantine(run_id, f"{note} (pids {named})" if pids else note)


def _owed(
    engine: Engine, wires: list[dict[str, Any]], ended: Mapping[str, int], last_at: datetime
) -> None:
    """The catch-up's owed work, once every observation is taken (spec-restart §6):
    the plans the store holds unfinished, in seq order, then the pending starts; then the first
    look at a resumed update's stop set (DL-432)."""
    engine.perform_owed_plans()
    _discharge_pending(engine, wires, ended, last_at)
    engine.update.look()


def _interrupted_drain(tail: list[tuple[int, Record]]) -> frozenset[str] | None:
    """The attempts the last incarnation's drain was stopping, when it never reached a shutdown
    record: the replayed lifecycle, not the last record's kind (spec-drain). A start after the
    draining record that recorded `drain_interrupted` closes it; a `shutdown_during_startup`
    does not, so a restart that failed early reports the drain again."""
    stopping: frozenset[str] | None = None
    for _, record in tail:
        if record.kind != "engine":
            continue
        event = record.payload.get("event")
        if event == "draining":
            stopping = frozenset(str(a) for a in record.payload.get("unsettled") or ())
        elif event in ("started", "clean_shutdown", "unclean_shutdown"):
            stopping = None
    return stopping


def _held_evidence(
    snapshot: Snapshot | None, tail: list[tuple[int, Record]]
) -> dict[str, dict[str, Any]]:
    """The `Interrupted` evidence each held job shows until its next start (spec-crash): the
    snapshot's, then the tail's hold plans and starts in seq order. Every value it reads was
    checked as the snapshot and the tail were read, so it is taken before the start activates
    anything (DL-585)."""
    evidence = (
        {} if snapshot is None else {job: dict(held) for job, held in snapshot.evidence.items()}
    )
    for _, record in tail:
        body = record.payload
        if record.kind == "follow_up" and isinstance(body.get("evidence"), dict):
            evidence[str(body["job"])] = {**body["evidence"], "run_number": body["run_number"]}
        elif record.kind == "dispatch":
            held = evidence.get(str(body["job"]))
            if held is not None and held["run_number"] != body["run_number"]:
                del evidence[str(body["job"])]
    return evidence


def _resume_watch(engine: Engine, job_ir: JobIR, attempt: OpenAttempt, last_at: datetime) -> None:
    """One open FW watch, from its spool (period-model ss2.2). A watcher has no attempt to rerun:
    it resumes only while the oracle's current run for its job is this run in STARTING or
    RUNNING; a complete log is fed through the stale-completion gate, never re-watched; a watch
    whose run ended is closed with no plan. An unfinished watch of a live run is not launched
    while an update in STOPPING holds its job in the dispatch filter or its stop list names
    this attempt: the update takes it up or closes it after its application (DL-526). Else it
    is taken up where an update's application takes one up (`Engine.take_up_watch`): an
    attempt whose job an update changed since its dispatch is replaced, and its log is not read
    for a completion (DL-566)."""
    from dsl41.runner_adapters import FileWatcherAdapter
    from dsl41.semantics import fw_existence_immediate

    assert engine.journal is not None
    job, run = job_ir.name, attempt.run_number
    spool = Path(attempt.spool) if attempt.spool is not None else None
    # DL-566: the observations were made for another definition; they complete nothing
    obsolete = engine.replaces(attempt)
    watch = read_watch_log(spool) if spool is not None and not obsolete else None
    adapter = engine.adapters.get("FW")
    if adapter is None:
        raise AssertionError(
            "_require_adapters already refuses a restart with an FW job and no FW adapter"
            " wired, so adapter cannot be None here"
        )
    # DL-258: an `immediate` watch with no minimum size is complete when the run's first poll
    # qualifies, and only the first: `watch_seq == 2` is exactly one poll line, and only attempt
    # one of the run has it (DL-566)
    immediate = isinstance(adapter, FileWatcherAdapter) and fw_existence_immediate(
        job_ir, adapter.existence
    )
    immediate_first_poll = (
        immediate and attempt.ordinal == 1 and watch is not None and watch.watch_seq == 2
    )
    if watch is not None and (watch.complete or (immediate_first_poll and watch.qualifying)):
        # PR-34a: the engine died between the completing poll and the STATUS input: the
        # completion is fed from the log, never re-polled
        if watch.last_at is None:
            raise AssertionError(
                "a complete or immediately-qualifying watch has at least one poll"
                " line, so last_at cannot be None (WatchLog invariant)"
            )
        # the outcome goes the live way, so an update in STOPPING may keep it (spec-restart §6)
        ended = ExitRecord(
            exit_code=0, ended_at=watch.last_at.isoformat(), wrapper_outcome="exited"
        )
        engine.adopt_attempt(facts_of(attempt), observed=False)
        engine.record_outcome(attempt.attempt, AttemptOutcome("natural", record=ended))
        return
    rt = engine.oracle.store.job.get(job)
    if rt is None or rt.run_number != run or rt.status not in LIVE:
        # DL-242: only a live row is watched again; the oracle ended the run, so plan `none`
        engine.adopt_attempt(facts_of(attempt), observed=False)
        engine.record_outcome(attempt.attempt, AttemptOutcome("stopped", cause="run ended"))
        return
    if engine.update.holds(job) or engine.update.stops(job, attempt.attempt):
        # DL-526: a watch the update holds or stops is not launched while it waits
        engine.update.hold_watch(job, run, attempt.attempt)
        return
    # an idempotent read: the adapter reconstructs progress from the log and appends no second
    # `start` line, under the attempt's recorded id (DL-118); or the attempt is replaced
    engine.take_up_watch(attempt)


# ---------------------------------------------------------------- the owed work and the barrier


def _discharge_pending(
    engine: Engine, wires: list[dict[str, Any]], ended: Mapping[str, int], last_at: datetime
) -> None:
    """Step 7: each pending dispatch has one deferred item for the loop, which dispatches it
    while its run is still current. A start the replayed tail decided with no `dispatch` record
    (the previous engine died between the decision and the record, DL-102) and whose run has
    not ended since (`Engine.unended`, DL-551) is made a `dispatch_pending` first, in the order
    derived, so it is durable until its `dispatch` commits. A run that already has an attempt,
    open or dispatched in the tail, a pending record, or a replacement its plan queued is not
    started again.

    A pending record whose run the replayed tail ended (`Replay.ended`: an input ended it, or a
    configuration removed or retyped its job), before or after the record, is discharged with no
    launch: an ended run is never wanted again. Only a store an earlier build wrote can hold
    one, since this build discharges it with the record that ends the run. Where the tail shows
    no end of the run, the record is carried out as recorded (DL-550, DL-551)."""
    assert engine.journal is not None
    table = engine.journal.open
    owed = sorted(table.pending.values(), key=lambda p: p.seq)
    wall = engine.clock.now()
    for pending in owed:
        if pending.run_number <= ended.get(pending.job, 0):
            engine.journal.append(discharged_record(pending.seq, engine.now_present(wall=wall)))
            continue
        # `Engine.defer` admits a pending start once, so one already queued stays covered (DL-425).
        engine.defer(Deferred(pending.job, pending.run_number, pending=pending.seq), after=last_at)
    covered = set(dispatched_runs(wires)) | {(p.job, p.run_number) for p in owed}
    covered |= {(a.job, a.run_number) for a in table.attempts.values()}
    covered |= {
        (plan.job, plan.run_number)
        for plan in table.plans.values()
        if any(step["step"] == "dispatch" for step in plan.steps)
    }
    unended, engine.unended = engine.unended, {}
    for job, run in unended:
        if (job, run) in covered:
            continue
        at = engine.now_present(wall=wall)
        rt = engine.oracle.store.job[job]
        scheduled = rt.status_at if rt.status_at is not None else at
        seq = engine.journal.append(pending_record(job, run, scheduled, at))
        engine.defer(Deferred(job, run, pending=seq), after=last_at)


def _record_start(
    engine: Engine, tail: list[tuple[int, Record]], missed: list[tuple[Event, str]]
) -> None:
    """The barrier's record, run by the loop once the catch-up is done: `drain_interrupted` when
    the last incarnation's records show a `draining` after its last start with no shutdown
    record, `engine started`, and the drop of each scheduler tick missed while down (E9)."""
    assert engine.journal is not None
    at = engine.now_present()
    draining = _interrupted_drain(tail) is not None
    if draining:
        engine.journal.engine("drain_interrupted", at)
    engine.journal.engine("started", at, config_rev=engine.config_rev, instance=engine.instance)
    for tick_ev, reason in missed:
        engine.journal.drop(tick_ev, reason)


def _missed_start_lines(
    down_from: datetime,
    down_to: datetime,
    missed: list[tuple[Event, str]],
    runtimes: Mapping[str, JobRuntime],
) -> list[str]:
    """Leave iced and already-armed held jobs out of the report; keep E9 drops intact (DL-483)."""
    jobs: dict[str, tuple[int, datetime]] = {}
    for tick, _ in missed:
        job = tick.job()
        assert job is not None
        runtime = runtimes[job]
        if runtime.on_ice or (runtime.on_hold and runtime.armed):
            continue
        down_from = min(down_from, tick.at)
        count, last = jobs.get(job, (0, tick.at))
        jobs[job] = count + 1, max(last, tick.at)
    total = sum(count for count, _ in jobs.values())
    if not total:
        return []
    starts = "1 scheduled start was" if total == 1 else f"{total} scheduled starts were"
    return [
        f"engine was down {format_local_at(down_from)} to {format_local_at(down_to)}; "
        f"{starts} missed and will not run late",
        *(
            f"  {job}: {count} missed, last {format_local_at(last)}"
            for job, (count, last) in sorted(jobs.items())
        ),
    ]


def _missed_ticks(engine: Engine, position: Position) -> tuple[datetime, list[tuple[Event, str]]]:
    """E9: the scheduler re-anchors at its durable frontier, inclusive, and every tick between
    it and now that the records did not adjudicate is dropped, never fired late (DL-45,
    DL-166). The drops go on `engine.drops` now and into the store at the barrier."""
    scheduler = engine.scheduler
    assert scheduler is not None and position.frontier is not None
    # always inclusive: with several jobs at one instant, a crash between the siblings' inputs
    # leaves the frontier at the tick with a sibling unrecorded
    scheduler.reset(position.frontier)
    now = engine.now_present(remember=False)
    sweep_upto = max(now, position.frontier)
    missed: list[tuple[Event, str]] = []
    for tick_ev in scheduler.pop_due(sweep_upto):
        if (tick_ev.job(), tick_ev.at.isoformat()) in position.ticks:
            continue
        reason = "scheduler tick missed while the engine was down; not fired late"
        tick_ev.source = "scheduler"
        missed.append((tick_ev, reason))
    engine.drops.extend(missed)  # PENDING: E9
    return sweep_upto, missed
