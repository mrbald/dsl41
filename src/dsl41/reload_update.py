"""The internal update module: the admission, the declared `UPDATE` chart, its tier and the
application (spec-reload "`dsl41 update`").

An update applies the captured candidate prepared for that request (DL-463).
It is durable, so it is a declared machine (DL-424): a crash between the journaled intent and the
application resumes it. An admission with nothing to stop goes from IDLE to APPLIED at once, and
its intent, its configuration row and its application commit in one store transaction, so a crash
leaves no intent alone to resume (DL-560).

STOPPING waits for the stop set; the look that finds none open goes to APPLIED (DL-562). The
generated lifecycle is in docs/chart-lifecycles.md; the diagram and rows are in
docs/state-machines.md#update.
Each apply row names the ordered application, journal, time advance and finish. The tier hands
its remaining intents to the update step after the journal (DL-488).

The admission runs before the event is posted, in the engine's single writer, and its answer is
the event's payload: `Admitted` or `Refused`. The admission guards read which one it is and,
for `Admitted`, whether its stop set is empty (DL-560). The spec's
`plan.live_rev != catalog.rev` is the `stale_plan` refusal. The chart does no I/O and reads no
clock; `UpdateTier` posts its events and performs its intents through `UpdateIntents`, which the
engine binds to the store and to the attempt chart (`stop` with cause `update_stop`).

The application is computed (`plan_application`) and then applied to the oracle in memory
(`apply_application`, through `Oracle.replace_catalog`). Per job: unchanged or seed-only,
nothing (DL-533); added, an INACTIVE row; removed, the row ends into a tombstone that keeps its
run number and flags, and a later update that adds the name back carries them; changed, the
definition is replaced in place and the row keeps status, ON_HOLD, ON_ICE, ON_NOEXEC, run
counters, run history and lookback.
A changed member with no date conditions whose lowered `condition:` changed gets one attempt at
the next input, after the queue's scan, if it still waits in its box's run (`woken_members`,
DL-564). The application selects the names and its `config applied` record keeps them as
`woken`; a replay reads them from there.
A global the candidate declares, the live catalog does not, and no row holds stores its
declared value, as written, at the next input; its revision moves there and each job that
reads it is looked at once (`seeded_globals`, DL-579). The record keeps the names as
`seeded`, only when there are any, and a replay reads them from there. Every other global,
consumed capacity and the clock are untouched; a resource the old definition of a changed job
names and the new one does not keeps its consumed bucket. The schedule plans follow in
`Scheduler.replace`.

A job the update stops takes the interruption rule once its attempt ends (spec-wiring 2b): an
attempt that ended on its own completes, a removed job is not relaunched, a marked one is held,
any other reruns under the new definition. The engine chooses this once when it journals the
application and fills `Application.stopped` for each job in the stop set; the record and the
reply read that one value.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

from dsl41.engine_charts import UPDATE_STOP, Intent
from dsl41.ir import CatalogIR
from dsl41.oracle import Oracle, update_seeds, update_wakes
from dsl41.oracle_state import JobRuntime
from dsl41.reload_diff import Change, Plan, catalog_hash_v2, condition_changed, retyped_jobs
from dsl41.reload_plan import Live, stop_runs
from dsl41.semantics import SemanticSwitches
from dsl41.semantics import resolve as resolve_switches
from dsl41.state_machine import (
    Context,
    Effects,
    Event,
    Exclusion,
    Executor,
    Outcome,
    Region,
    Row,
    State,
    Statechart,
)
from dsl41.timezones import alias_table
from datetime import datetime

#: The key of the one instance on a request's executor.
UPDATE_KEY: Final = "update"

# -- events

#: The admission's answer. The payload is `Admitted` or `Refused`.
UPDATE_ADMITTED: Final = "update_admitted"
#: Look at the stop set after one update step (DL-487).
LOOK: Final = "look"
#: One job of the stop set ended. The payload is the job's name.
EXIT_RECORDED: Final = "exit_recorded"

# -- intents, in the order an outcome lists them

#: Journal the update's intent: (token, stop set).
JOURNAL_INTENT: Final = "journal_intent"
#: Stop one job's attempt with cause `update_stop`. The detail is the job.
STOP_ATTEMPT: Final = "stop_attempt"
#: Apply the plan in memory. The detail is the token.
APPLY: Final = "apply"
#: Journal the application. The detail is the token.
JOURNAL_APPLIED: Final = "journal_applied"
#: Journal the intent, the configuration row and the application in one store transaction
#: (DL-560). The detail is the token.
JOURNAL_UPDATE: Final = "journal_update"
#: Advance time after the application so its owed queue scan runs first (DL-488).
ADVANCE_TIME: Final = "advance_time"
#: Commit kept outcomes, release held starts, notify listeners and answer (DL-488).
FINISH: Final = "finish"

# -- refusal codes (the wiring adds them to docs/control-protocol.md ss2)

STALE_PLAN: Final = "stale_plan"
UPDATE_IN_PROGRESS: Final = "update_in_progress"
#: The update changes box membership while it has a stop or a touched tree is active (DL-559).
TREE_ACTIVE: Final = "tree_active"

#: The states of the chart's outer phase region.
UPDATE_STATES: Final = ("IDLE", "STOPPING", "APPLIED", "REFUSED")

#: What the interruption rule chooses for a stopped job (spec-wiring 2b, the follow-up kinds).
type OnStop = Literal["complete", "rerun", "hold", "none"]


@dataclass(frozen=True)
class Admitted:
    """The admission's yes: the plan's token, the jobs it stops, sorted, and the names no
    dispatch may start while it stops (`filter_of`, DL-527): the jobs the update names, which
    are the plan's added, changed and removed jobs (DL-559). The jobs it stops are the rows'
    `stop_set` and, at the engine, every named job with a process the engine owns, whatever its
    row says (DL-525)."""

    token: str
    stop_set: tuple[str, ...]
    dispatch_filter: frozenset[str]
    #: (job, run number) for each job of the stop set: the run its stop interrupts, the run
    #: of the process the engine owns when it owns one (DL-525)
    stop_runs: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Refused:
    """The admission's no: the code and the names it concerns, sorted (none for `stale_plan`;
    the open update's token for `update_in_progress`; the stops and the active jobs of the
    touched trees for `tree_active`, DL-559)."""

    token: str
    code: Literal["stale_plan", "update_in_progress", "tree_active"]
    names: tuple[str, ...] = ()


def plan_of(document: Mapping[str, Any], live: CatalogIR) -> Plan:
    """The `Plan` a stored `plan.json` describes, read against the live catalog it was diffed
    with: the live box of each removed or changed job and the removed boxes come from there. A
    plan without `seed_only` has none (DL-533)."""
    removed = tuple(document["removed"])
    changed = tuple(
        Change(item["name"], item["old_hash"], item["new_hash"], item["reason"])
        for item in document["changed"]
    )
    seed_only = tuple(
        Change(item["name"], item["old_hash"], item["new_hash"])
        for item in document.get("seed_only", ())
    )
    prior = [(name, live.jobs[name].box.box_name) for name in removed]
    prior += [(change.name, live.jobs[change.name].box.box_name) for change in changed]
    return Plan(
        added=tuple(document["added"]),
        removed=removed,
        changed=changed,
        unchanged=tuple(document["unchanged"]),
        prior_boxes=tuple(sorted(prior)),
        edited_boxes=tuple(name for name in removed if live.jobs[name].job_type == "BOX"),
        seed_only=seed_only,
    )


def filter_of(plan: Plan) -> frozenset[str]:
    """The names no dispatch may start while the update stops (DL-522, DL-525, DL-527): the
    jobs the update names, which are the plan's added, changed and removed jobs (DL-559). It is
    computed once, at admission, and recorded in the intent's `filter`; a restart holds exactly
    the names recorded there."""
    return frozenset([*plan.added, *(change.name for change in plan.changed), *plan.removed])


def admission_data(plan_doc: Mapping[str, Any], *, live: Live) -> Admitted:
    """Build admitted data for a current prepared candidate: its stops, each under the run it
    interrupts (`stop_runs`: the rows' stops and the processes the engine owns, DL-525), and
    its dispatch filter (DL-463). An admission restarts no box (DL-559)."""
    plan = plan_of(plan_doc, live.catalog)
    runs = stop_runs(plan, live)
    return Admitted(str(plan_doc["token"]), tuple(runs), filter_of(plan), tuple(runs.items()))


# -- the chart


@dataclass
class UpdateRecord:
    """The data of an update instance: its token, the jobs still to stop, and the refusal."""

    token: str | None = None
    open: set[str] = field(default_factory=set)
    refusal: Refused | None = None


def _some_to_stop(ctx: Context) -> bool:
    """An admission with a job to stop."""
    payload = ctx.event.payload
    return isinstance(payload, Admitted) and bool(payload.stop_set)


def _none_to_stop(ctx: Context) -> bool:
    """An admission with nothing to stop (DL-560)."""
    payload = ctx.event.payload
    return isinstance(payload, Admitted) and not payload.stop_set


def _refused(ctx: Context) -> bool:
    return isinstance(ctx.event.payload, Refused)


def _none_open(ctx: Context) -> bool:
    return not ctx.data.open


def _some_open(ctx: Context) -> bool:
    return not _none_open(ctx)


def _begin_stopping(ctx: Context) -> Effects:
    """Keep the token and the stop set; journal the intent, then stop each job in the set."""
    record: UpdateRecord = ctx.data
    admitted: Admitted = ctx.event.payload
    record.token = admitted.token
    record.open = set(admitted.stop_set)
    return Effects(
        intents=(
            Intent(JOURNAL_INTENT, (admitted.token, admitted.stop_set)),
            *(Intent(STOP_ATTEMPT, job) for job in admitted.stop_set),
        )
    )


def _refuse(ctx: Context) -> Effects:
    """Keep the refusal; the reply is the tier's."""
    record: UpdateRecord = ctx.data
    refusal: Refused = ctx.event.payload
    record.token = refusal.token
    record.refusal = refusal
    return Effects()


def _one_down(ctx: Context) -> Effects:
    """One job of the stop set ended: it leaves the open set."""
    record: UpdateRecord = ctx.data
    record.open.discard(ctx.event.payload)
    return Effects()


def _apply(ctx: Context) -> Effects:
    """Apply, journal, advance time, then finish (DL-488, DL-562)."""
    record: UpdateRecord = ctx.data
    return Effects(
        intents=tuple(
            Intent(name, record.token) for name in (APPLY, JOURNAL_APPLIED, ADVANCE_TIME, FINISH)
        )
    )


def _apply_at_once(ctx: Context) -> Effects:
    """Keep the token; apply, journal the intent with the application in one transaction,
    advance time, then finish (DL-560)."""
    record: UpdateRecord = ctx.data
    admitted: Admitted = ctx.event.payload
    record.token = admitted.token
    return Effects(
        intents=tuple(
            Intent(name, admitted.token) for name in (APPLY, JOURNAL_UPDATE, ADVANCE_TIME, FINISH)
        )
    )


#: One update request, from its admission to its application or its refusal.
UPDATE: Final = Statechart(
    name="update",
    root=State(
        "update",
        regions=(
            Region(
                "phase",
                "IDLE",
                (
                    State("IDLE"),
                    State("STOPPING"),
                    State("APPLIED", final=True),
                    State("REFUSED", final=True),
                ),
            ),
        ),
    ),
    rows=(
        Row(
            "update.01",
            "IDLE",
            UPDATE_ADMITTED,
            "STOPPING",
            guard="some_to_stop",
            action="begin_stopping",
        ),
        Row("update.02", "IDLE", UPDATE_ADMITTED, "REFUSED", guard="refused", action="refuse"),
        Row("update.04", "STOPPING", EXIT_RECORDED, kind="internal", action="one_down"),
        Row("update.06", "STOPPING", LOOK, kind="internal", guard="some_open"),
        Row(
            "update.07",
            "IDLE",
            UPDATE_ADMITTED,
            "APPLIED",
            guard="none_to_stop",
            action="apply_at_once",
        ),
        Row("update.08", "STOPPING", LOOK, "APPLIED", guard="none_open", action="apply"),
    ),
    guards={
        "some_to_stop": _some_to_stop,
        "none_to_stop": _none_to_stop,
        "refused": _refused,
        "none_open": _none_open,
        "some_open": _some_open,
    },
    actions={
        "begin_stopping": _begin_stopping,
        "refuse": _refuse,
        "one_down": _one_down,
        "apply": _apply,
        "apply_at_once": _apply_at_once,
    },
    clock="logical",
    exclusions=(
        Exclusion("IDLE", LOOK, "the engine looks only after an admission"),
        Exclusion("IDLE", EXIT_RECORDED, "the tier posts it only while the update stops"),
        Exclusion("STOPPING", UPDATE_ADMITTED, "the tier admits its one request once"),
    ),
)


# -- the application


@dataclass(frozen=True)
class Application:
    """What applying a plan does: the new catalog with its revision and hash, the hash of the
    live catalog `reread` diffed against, the per-job sets, the flags a re-added name gets back
    from its tombstone, and, for each job of the admitted stop set, the interruption rule's
    answer (spec-wiring 2b steps 2 to 5). `seed_only` is (job, live seed, candidate seed) for each
    kept job whose `status:` line alone changed: shown, never acted on (DL-533)."""

    token: str
    rev: int
    digest: str
    live_digest: str
    catalog: CatalogIR = field(repr=False)
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    restored: tuple[tuple[str, tuple[str, ...]], ...]
    stopped: tuple[tuple[str, OnStop], ...] = ()
    #: the candidate's estate settings (`reload_plan.estate_settings`), swapped with the catalog
    settings: Mapping[str, Any] = field(default_factory=dict)
    seed_only: tuple[tuple[str, str | None, str | None], ...] = ()
    #: the changed members the next input gives one attempt, sorted (`woken_members`, DL-564)
    woken: tuple[str, ...] = ()
    #: the globals the next input sets to their declared values, sorted (`seeded_globals`,
    #: DL-579)
    seeded: tuple[str, ...] = ()

    @property
    def timezone(self) -> str | None:
        """The estate's base zone, the scheduler's `default_tz`."""
        zone = self.settings.get("timezone")
        return zone if isinstance(zone, str) else None

    @property
    def tz_aliases(self) -> Mapping[str, str] | None:
        """The timezone map; None when the estate supplies none (DL-151)."""
        aliases = self.settings.get("timezone_aliases")
        return None if aliases is None else dict(aliases)

    @property
    def switches(self) -> SemanticSwitches:
        """The semantic switches the estate runs under (DL-252)."""
        return resolve_switches(self.settings.get("semantics") or {})


def flags_of(job: JobRuntime) -> tuple[str, ...]:
    return tuple(
        flag
        for flag, on in (
            ("ON_HOLD", job.on_hold),
            ("ON_ICE", job.on_ice),
            ("ON_NOEXEC", job.on_noexec),
        )
        if on
    )


def live_of(live_state: Oracle, settings: Mapping[str, object], revision: int) -> Live:
    """The engine's `Live` from its oracle: the catalog, each row's status, and the flags each
    tombstone kept, so `reread` can show what a re-added name gets back."""
    store = live_state.store
    return Live(
        live_state.catalog,
        settings,
        revision,
        {name: row.status for name, row in store.job.items()},
        {name: flags_of(row) for name, row in store.tombstones.items() if flags_of(row)},
        {name: row.run_number for name, row in store.job.items()},
    )


def plan_application(
    live_state: Oracle,
    candidate: CatalogIR,
    plan: Mapping[str, Any],
) -> Application:
    """The application of the stored plan `plan` to the oracle `live_state`, computed only.

    The plan must describe the oracle's catalog: its added and removed names are the two sides'
    difference plus the jobs whose type changed, and its changed and unchanged names are the
    rest, or ValueError. The engine fills `stopped` when it journals the application, from
    its chosen follow-up plans (spec-wiring 2b).
    """
    live_names = live_state.catalog.jobs.keys()
    cand_names = candidate.jobs.keys()
    retyped = retyped_jobs(live_state.catalog, candidate)
    added = tuple(sorted((cand_names - live_names) | retyped))
    removed = tuple(sorted((live_names - cand_names) | retyped))
    changed = tuple(sorted(item["name"] for item in plan["changed"]))
    kept = sorted([*changed, *plan["unchanged"]])
    seeds = sorted(item["name"] for item in plan.get("seed_only", ()))
    if (
        (tuple(plan["added"]), tuple(plan["removed"])) != (added, removed)
        or kept != sorted((live_names & cand_names) - retyped)
        or not set(seeds) <= set(plan["unchanged"])
    ):
        raise ValueError(f"plan {plan['token']} does not describe the live catalog")
    tombstones = live_state.store.tombstones
    return Application(
        token=str(plan["token"]),
        rev=int(plan["live_rev"]) + 1,
        digest=catalog_hash_v2(candidate),
        live_digest=str(plan["live_digest"]),
        catalog=candidate,
        added=added,
        changed=changed,
        removed=removed,
        restored=tuple(
            (name, flags_of(tombstones[name]))
            for name in added
            if name in tombstones and flags_of(tombstones[name])
        ),
        settings=dict(plan["settings"]),
        seed_only=tuple(
            (
                name,
                live_state.catalog.jobs[name].sem.initial_status,
                candidate.jobs[name].sem.initial_status,
            )
            for name in seeds
        ),
        woken=woken_members(live_state.catalog, candidate, changed),
        seeded=seeded_globals(live_state, candidate),
    )


def seeded_globals(live_state: Oracle, candidate: CatalogIR) -> tuple[str, ...]:
    """DL-579: the globals an application sets, sorted: each is declared by `candidate` and not
    by the live catalog, and has no row, so a value a SET_GLOBAL gave it first stays. A tombstone
    is no row: a deleted name is set again and continues from its revision. A name both catalogs
    declare is never set, whatever its value or its row."""
    declared = live_state.catalog.globals_declared
    rows = live_state.store.globals_
    return tuple(
        sorted(
            name for name in candidate.globals_declared if name not in declared and name not in rows
        )
    )


def woken_members(
    live: CatalogIR, candidate: CatalogIR, changed: Collection[str]
) -> tuple[str, ...]:
    """DL-564: the changed jobs an application gives one attempt, sorted: each sits in a box,
    has no date conditions in `candidate`, and has a lowered `condition:` that differs from its
    `live` one. A seed-only, added, removed or retyped job is never changed."""
    return tuple(
        sorted(
            name
            for name in changed
            if candidate.jobs[name].box.box_name is not None
            and candidate.jobs[name].schedule is None
            and condition_changed(live.jobs[name], candidate.jobs[name])
        )
    )


def apply_application(
    live_state: Oracle, application: Application, *, revision: int, at: datetime | None = None
) -> None:
    """Swap the oracle's catalog for the application's (`Oracle.replace_catalog`), between
    inputs. `revision` is the engine's catalog revision: it must be the one the plan was diffed
    against, and the oracle's catalog must hash to the one `reread` recorded, or ValueError and
    nothing changes. The admission's one-update rule keeps both true; this is the belt."""
    if revision != application.rev - 1:
        raise ValueError(
            f"plan {application.token}: the engine is at revision {revision},"
            f" the plan was diffed against {application.rev - 1}"
        )
    if catalog_hash_v2(live_state.catalog) != application.live_digest:
        raise ValueError(f"plan {application.token}: the live catalog moved since it was computed")
    live_state.replace_catalog(
        application.catalog,
        semantics=application.switches,
        tz_aliases=alias_table(application.tz_aliases),
        default_tz=application.timezone,
        woken=update_wakes(application.woken, application.rev),
        seeded=update_seeds(application.seeded, application.catalog, application.rev),
        schedule_at=at,
    )


# -- the tier


class UpdateIntents(Protocol):
    """The effects an update asks for. The engine binds them; a test records them."""

    def journal_intent(self, token: str, stop_set: tuple[str, ...]) -> None: ...

    def stop_attempt(self, job: str, cause: str) -> None: ...

    def apply(self, application: Application) -> None: ...

    def journal_applied(self, application: Application) -> Application: ...

    def journal_update(self, application: Application) -> Application: ...


class UpdateTier:
    """One update request on its own executor: it posts the chart's events and performs the
    intents its outcomes report, in order, through `intents`.

    `prepare` computes the application from the admitted decision when the chart reaches
    APPLIED, so it reads the oracle as it is after the stops. `exit_recorded` takes the end of
    any attempt and posts only for a job still in the open set. An admission with nothing to stop
    applies and journals in its own post, and `admit` returns the time advance and the finish;
    that step posts no `look` (DL-560). After any other update step the engine posts one `look`
    (DL-487); the look that finds no stop open applies and journals, and returns the time advance
    and the finish for that step to perform in order (DL-488, DL-562).

    A raise from `prepare` or from an intent propagates out of the call that posted the event.
    It is a crash, not a state: the engine dies, and replay installs what the store holds. After
    a journaled intent alone, startup step 4 resumes the update from it (`resume`); an admission
    with nothing to stop leaves either nothing of itself or its whole application (DL-560). The
    chart's APPLIED after such a raise is never read.
    """

    def __init__(self, intents: UpdateIntents, prepare: Callable[[Admitted], Application]) -> None:
        self._intents = intents
        self._prepare = prepare
        self._admitted: Admitted | None = None
        self._record = UpdateRecord()
        self._filter: frozenset[str] = frozenset()
        self._application: Application | None = None
        self._executor = Executor()
        self._executor.start(UPDATE_KEY, UPDATE, self._record)
        self._executor.run()

    @property
    def state(self) -> str:
        (leaf,) = self._executor.active(UPDATE_KEY) & set(UPDATE_STATES)
        return leaf

    @property
    def open(self) -> frozenset[str]:
        """The jobs of the stop set whose attempt has not ended."""
        return frozenset(self._record.open)

    @property
    def refusal(self) -> Refused | None:
        return self._record.refusal

    @property
    def application(self) -> Application | None:
        """The application, once applied."""
        return self._application

    @property
    def dispatch_filter(self) -> frozenset[str]:
        """The names no dispatch may start: while the update stops, the jobs it names
        (`filter_of`, DL-527); none otherwise."""
        return self._filter if self.state == "STOPPING" else frozenset()

    def admit(self, decision: Admitted | Refused) -> tuple[Admitted | Refused, tuple[Intent, ...]]:
        """Post the admission's answer; answer it with the intents its row hands back to the
        update step: those after the journal of an admission with nothing to stop, which applies
        at once (DL-560), and none otherwise. A tier that already took one answers
        `update_in_progress` naming its own token instead, and changes nothing. The dispatch
        filter is installed once the chart is in STOPPING, before any stop is performed."""
        if self.state != "IDLE":
            return Refused(decision.token, UPDATE_IN_PROGRESS, (str(self._record.token),)), ()
        outcomes = self._executor.dispatch(UPDATE_KEY, Event(UPDATE_ADMITTED, decision))
        if isinstance(decision, Admitted):
            self._admitted = decision
            self._filter = decision.dispatch_filter
        return decision, self._perform_all(outcomes)

    def resume(self, admitted: Admitted, still_open: Collection[str]) -> None:
        """Restore an update whose intent is journaled and whose application is not (spec-crash
        step 4): STOPPING with the jobs whose attempt has not ended yet. The caller's look
        drives the application in the loop (DL-487)."""
        self._admitted = admitted
        self._record.token = admitted.token
        self._record.open = set(still_open)
        self._filter = admitted.dispatch_filter
        self._executor = Executor()
        self._executor.restore(UPDATE_KEY, UPDATE, {"update", "STOPPING"}, self._record)

    def look(self) -> tuple[Intent, ...]:
        """Look at the stop set: with none open, apply and journal and return the time advance
        and the finish (DL-488, DL-562); else, and once the update is final, return none."""
        return self._perform_all(self._executor.dispatch(UPDATE_KEY, Event(LOOK)))

    def exit_recorded(self, job: str) -> None:
        """An attempt of `job` ended."""
        if self.state != "STOPPING" or job not in self._record.open:
            return
        self._send(EXIT_RECORDED, job)

    def _send(self, name: str, payload: object = None) -> None:
        pending = self._perform_all(self._executor.dispatch(UPDATE_KEY, Event(name, payload)))
        assert not pending, "_send cannot hand back intents"

    def _perform_all(self, outcomes: Sequence[Outcome]) -> tuple[Intent, ...]:
        pending: list[Intent] = []
        for outcome in outcomes:
            for intent in outcome.intents:
                if intent.name in (ADVANCE_TIME, FINISH):
                    pending.append(intent)
                else:
                    assert not pending  # DL-488: the handed-back intents follow the journal
                    self._perform(intent)
        return tuple(pending)

    def _perform(self, intent: Intent) -> None:
        if intent.name == JOURNAL_INTENT:
            token, stops = intent.detail
            self._intents.journal_intent(token, stops)
        elif intent.name == STOP_ATTEMPT:
            self._intents.stop_attempt(intent.detail, UPDATE_STOP)
        elif intent.name == APPLY:
            assert self._admitted is not None  # APPLIED is reached from an admission only
            self._application = self._prepare(self._admitted)
            self._intents.apply(self._application)
        elif intent.name == JOURNAL_UPDATE:  # follows APPLY in one outcome (DL-560)
            assert self._application is not None
            self._application = self._intents.journal_update(self._application)
        else:  # JOURNAL_APPLIED, which follows APPLY in one outcome
            assert intent.name == JOURNAL_APPLIED and self._application is not None
            self._application = self._intents.journal_applied(self._application)


__all__ = [
    "ADVANCE_TIME",
    "APPLY",
    "EXIT_RECORDED",
    "FINISH",
    "JOURNAL_APPLIED",
    "JOURNAL_INTENT",
    "JOURNAL_UPDATE",
    "LOOK",
    "STALE_PLAN",
    "TREE_ACTIVE",
    "STOP_ATTEMPT",
    "UPDATE_IN_PROGRESS",
    "UPDATE",
    "UPDATE_ADMITTED",
    "UPDATE_KEY",
    "UPDATE_STATES",
    "Admitted",
    "Application",
    "OnStop",
    "Refused",
    "UpdateIntents",
    "UpdateRecord",
    "UpdateTier",
    "admission_data",
    "apply_application",
    "flags_of",
    "live_of",
    "plan_application",
    "plan_of",
    "seeded_globals",
    "woken_members",
]
