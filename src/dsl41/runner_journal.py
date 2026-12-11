"""The engine's record over its store: the record kinds, the writer, the wire projection, the
open table, the snapshot, and replay (DL-424; spec-wiring 1b).

The store (`runner_store`) is the engine's only durable record. `Journal` is the one writer over
it: every record it appends is in a kind below, and every append is one store transaction.

Record kinds (`Record.kind`) and what each payload holds:

- `input`: one admitted attempt (concurrency-model ss4 step 4): `index`, `at`, `request_id`,
  `fingerprint`, and, for an input with a verb, `kind`, `payload` and `source`; `expect` and
  `claimed_actor` ride where the input was externally requested. A verbless input is a time
  observation (DL-44): replay reproduces the timers it fired.
- `decision`: the verdict that attempt got (step 7), with its `fingerprint` and the revisions it
  moved. The header's `request_id` is the store's unique column, so an exact retry finds it.
  An attempt and its decision are appended in one transaction, so replay and a retry never see
  half an admission.
- `dispatch`: one attempt's launch intent before the spawn: `job`, `run_number`, `attempt` (the
  `run_id` the wrapper spec carries, DL-118), `ordinal`, `spool`, `env` (the invocation, crash
  spec) and `started_at`. `discharges` names a `dispatch_pending` it ends.
- `dispatch_pending`: a start decision the engine did not dispatch (`event: pending`), and its
  discharge (`event: discharged`).
- `outcome`: an attempt's end and how it was observed: `natural`, `spawn_failed`, `stopped` or
  `unobservable`, with the STATUS fields the adapter's result maps to.
- `follow_up`: the plan the interruption rule chose for one outcome (`event: plan`), appended
  with the outcome; and each step's done mark (`event: done`), appended with the step's
  effect.
- `drop`: a scheduler tick missed across downtime (E9).
- `preflight`: the ss8 WARN items the engine started under.
- `config`: a configuration rev the engine applied (`event: applied`), with, for an update,
  the plan's token and what it added, changed and removed; and an update's `event: intent`
  while it stops: the token, the stop set with each attempt it stops, the dispatch filter,
  `restart_boxes: []` (DL-562), and the request's id (the store's unique column) and
  fingerprint (spec-wiring 1b).
- `engine`: the engine's own life: `started`, `draining`, `clean_shutdown`, `unclean_shutdown`,
  `shutdown_during_startup`, `drain_interrupted`, `snapshot`.

The subscribe stream sends the records of docs/control-protocol.md ss5 in the shapes it fixes
(`wire_record`): `segment` from `config`, `input` and `advance` from `input`, and `decision`,
`dispatch`, `drop` and `preflight` from their own kinds. The other kinds are not on the wire.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import sys

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from dsl41.canon import CanonError, canonical_bytes, decode, hash_over, is_wire_int, naive_utc
from dsl41.engine_charts import ORACLE_KILL, UPDATE_STOP
from dsl41.oracle import Oracle, update_seeds, update_wakes
from dsl41.job_schedule import ScheduleResume, ScheduleSettlement, fault_payload, read_faults
from dsl41.oracle_state import (
    LIVE_OR_QUEUED,
    CarriedRows,
    Event,
    ProtectedRun,
    RuntimeState,
    TraceEntry,
    check_carried_rows,
)
from dsl41.runner_admission import (
    RUN_NUMBER_END,
    RUN_NUMBER_MIN,
    ApplyResult,
    Attempt,
    DecisionIndex,
    Frontiers,
    OwedTerminal,
    TimeHalfStop,
    apply_attempt,
    describe_input,
    dispatch_plan,
    fresh_event,
)
from dsl41.runner_clock import EngineError
from dsl41.runner_codes import STORED_CODES
from dsl41.ir import IRVersionError, check_ir_version
from dsl41.runner_config import IR_VERSION_REMEDY, Configuration, oracle_reading
from dsl41.runner_ledger import STATE_MACHINE_VERSION, Proof
from dsl41.runner_store import (
    CUTOVER_SEQ,
    ConfigRow,
    Record,
    RecordOwner,
    RunOpening,
    SqliteStore,
    Store,
    StoreError,
    UnreadableRecord,
    uncovered_cut,
)
from dsl41.state_machine import (
    Context,
    Effects,
    Exclusion,
    Executor,
    Outcome,
    Region,
    Row,
    State,
    Statechart,
    StatechartError,
)
from dsl41.state_machine import Event as ChartEvent

if TYPE_CHECKING:  # annotation only
    from dsl41.runner_preflight import PreflightItem


#: period-model ss11a pins `run_id` to a filename-safe grammar: the canonical uuid4 string form.
#: Every writer and acceptor of a bound run_id checks it, because a freehand string would pass
#: presence checks and split the one key DL-118 keeps whole.
RUN_ID_RE: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def is_valid_run_id(run_id: str) -> bool:
    return RUN_ID_RE.fullmatch(run_id) is not None


#: The store file under a run root.
STORE_NAME: Final[str] = "engine.db"

#: The record kinds this binary writes and reads (module docstring).
KINDS: Final[frozenset[str]] = frozenset(
    {
        "input",
        "decision",
        "dispatch",
        "dispatch_pending",
        "outcome",
        "follow_up",
        "drop",
        "preflight",
        "config",
        "engine",
    }
)

#: The `engine` record's events.
ENGINE_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "started",
        "draining",
        "clean_shutdown",
        "unclean_shutdown",
        "shutdown_during_startup",
        "drain_interrupted",
        "snapshot",
        "attempt_stop_accepted",
    }
)

#: The `config` record's events: an update's `intent` while it stops, and an applied rev.
CONFIG_EVENTS: Final[frozenset[str]] = frozenset({"intent", "applied"})


class StopProjectionError(ValueError):
    """An authentic stop receipt required by replay disagrees with its ledger."""


#: The keys of the wire's `segment` record (control-protocol ss5), which an `applied` record
#: carries beside the application it describes.
SEGMENT_KEYS: Final = (
    "rev",
    "at",
    "catalog_hash",
    "runtime_hash",
    "state_machine_version",
    "baseline_id",
    "clock_domain",
)

#: How an attempt ended, as its `outcome` record says.
OUTCOMES: Final[frozenset[str]] = frozenset({"natural", "spawn_failed", "stopped", "unobservable"})

#: The plans the interruption rule chooses (spec-wiring 2b).
PLANS: Final[frozenset[str]] = frozenset({"complete", "hold", "rerun", "none"})

#: What a refusal of stored state tells the operator (incident-triage, DL-585).
STORED_REMEDY: Final = (
    "nothing was changed: keep the run root as it is and escalate this line as a dsl41 fault"
    " (incident-triage)"
)

#: What the engine's refusal of a snapshot it is about to write tells the operator: the start
#: that follows runs from the earlier snapshot (incident-triage, DL-585).
UNWRITTEN_REMEDY: Final = (
    "this snapshot was not stored and the earlier one stays; the engine stops: report this line"
    " as a dsl41 fault (incident-triage)"
)


def check_dispatch(body: Mapping[str, Any]) -> None:
    """Require the durable invocation and literal paths of state version 28 (DL-447)."""
    from dsl41.runner_environment import GENERATED_NAMES, INSTANCE_NAMES, NAME, STREAM_ATTRIBUTES

    try:
        for key in ("first_dispatch_seq", "run_number", "ordinal", "rev"):
            if not is_wire_int(body[key]) or body[key] < (0 if key == "rev" else 1):
                raise ValueError(f"invalid {key}")
        if body["spool"] is not None and (
            not isinstance(body["spool"], str) or "\0" in body["spool"]
        ):
            raise ValueError("invalid spool")
        if not isinstance(body["job"], str) or not body["job"]:
            raise ValueError("invalid job")
        if not is_valid_run_id(body["attempt"]):
            raise ValueError("invalid attempt")
        for key in ("env", "inherited"):
            values = body[key]
            if not isinstance(values, dict) or any(
                not isinstance(k, str)
                or NAME.fullmatch(k) is None
                or not isinstance(v, str)
                or "\0" in v
                for k, v in values.items()
            ):
                raise ValueError(f"invalid {key}")
        env = body["env"]
        expected = {
            "DSL41_JOB": body["job"],
            "AUTO_JOB_NAME": body["job"],
            "DSL41_RUN_NUMBER": str(body["run_number"]),
            "DSL41_ATTEMPT": str(body["ordinal"]),
            "AUTORUN": f"{body['first_dispatch_seq']}-{body['ordinal']}",
        }
        if any(env.get(k) != value for k, value in expected.items()):
            raise ValueError("invocation identity disagrees with dispatch")
        if not env.get("DSL41_RUN"):
            raise ValueError("missing DSL41_RUN")
        tag = json.loads(base64.urlsafe_b64decode(env["DSL41_RUN"]))
        if not isinstance(tag, dict) or any(
            tag.get(k) != body[v]
            for k, v in (("run_id", "attempt"), ("job", "job"), ("run_number", "run_number"))
        ):
            raise ValueError("DSL41_RUN disagrees with dispatch")
        datetime.fromisoformat(env["DSL41_SCHEDULED_AT"])
        # a start time the history converts to UTC (DL-585)
        _utc(body["started_at"], "started_at")
        if set(body["inherited"]) & (set(env) | GENERATED_NAMES | INSTANCE_NAMES):
            raise ValueError("invalid referenced inherited names")
        cwd = body["cwd"]
        if not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute():
            raise ValueError("invalid cwd")
        paths = body["paths"]
        if not isinstance(paths, dict) or set(paths) not in (set(), set(STREAM_ATTRIBUTES)):
            raise ValueError("invalid paths")
        if any(
            value is not None
            and (not isinstance(value, str) or "\0" in value or not Path(value).is_absolute())
            for value in paths.values()
        ):
            raise ValueError("invalid absolute stream path")
    except (KeyError, TypeError, ValueError) as exc:
        raise EngineError(f"invalid version-28 dispatch data: {exc} (DL-447)") from exc


def _check_dispatch_seq(
    body: Mapping[str, Any],
    seq: int,
    prior: Mapping[str, Any] | None = None,
    *,
    history: bool = True,
) -> None:
    first = body["first_dispatch_seq"]
    if first > seq or (
        not history
        and body["ordinal"] == 1
        and first != seq
        and (prior is None or prior["run_number"] != body["run_number"])
    ):
        raise EngineError("version-28 dispatch sequence disagrees with S (DL-447)")
    if (
        prior is not None
        and prior["run_number"] == body["run_number"]
        and (prior["first_dispatch_seq"] != first)
    ):
        raise EngineError("version-28 replacement changes S (DL-447)")


#: The kind of a plan's one step, by plan (`runner_attempts.follow_up_plan`, DL-426); a `none`
#: plan has no step.
STEP_OF_PLAN: Final = MappingProxyType({"complete": "feed", "hold": "hold", "rerun": "dispatch"})

#: The keys of a `dispatch` step, and of a `feed` or `hold` step (`Engine._step_body`).
_DISPATCH_STEP: Final = frozenset({"step", "attempt", "ordinal", "env", "after"})
_STATUS_STEP: Final = frozenset({"step", "payload"})

#: The instant a step's STATUS payload is checked at: the schema does not read it.
_ANY_INSTANT: Final = datetime(2000, 1, 1)


def _parsed(value: str, field: str) -> datetime:
    """`value` read as an ISO 8601 instant, or ValueError naming `field`."""
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} {value!r} is not an ISO 8601 timestamp") from None


def _naive(value: object, field: str) -> str:
    """`value`, a timestamp with no zone: the end a restart compares with its naive frontier
    (`Engine.perform_plan`), or ValueError naming `field`."""
    if _parsed(_timestamp(value, field), field).tzinfo is not None:
        raise ValueError(f"{field} {value!r} carries a zone; the engine's instants carry none")
    return str(value)


def _rev(value: object) -> int:
    """A configuration rev: an integer from 1, not a boolean, or ValueError."""
    if not is_wire_int(value) or value < 1:
        raise ValueError(f"config_rev is {value!r}, not an integer from 1")
    return value


def check_intent(intent: Mapping[str, Any]) -> None:
    """An update's `config intent` in the form the restart's resume reads it
    (`runner_update.EngineUpdate.resume`, `admitted_of`), or ValueError naming the field
    (DL-432, DL-585): its token as text; `live_rev`, when present, an integer from 1; each stop
    entry an object naming a job, a run number from 0, the attempt's run id or none, and its
    cause as text or none; the filter a list of names; `request_id`, when present, text.
    `restart_boxes` is the record check's (`check_restart_boxes`)."""
    token = intent.get("token")
    if not isinstance(token, str) or not token:
        raise ValueError(f"config intent token is {token!r}, not text")
    live = intent.get("live_rev", 1)
    if not is_wire_int(live) or live < 1:
        raise ValueError(f"config intent live_rev is {live!r}, not an integer from 1")
    stop = intent.get("stop", [])
    if not isinstance(stop, list):
        raise ValueError(f"config intent stop is {stop!r}, not a list")
    for n, entry in enumerate(stop):
        where = f"config intent stop[{n}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} is {entry!r}, not an object")
        if "attempt" not in entry:
            raise ValueError(f"{where} has no attempt (the writer records null for none)")
        job, run, attempt = entry.get("job"), entry.get("run_number"), entry.get("attempt")
        if not isinstance(job, str) or not job:
            raise ValueError(f"{where}.job is {job!r}, not a job name")
        # a job the update names that never ran, or has no run the engine owns, is run 0
        # (`reload_plan.stop_runs`)
        if not is_wire_int(run) or run < 0:
            raise ValueError(f"{where}.run_number is {run!r}, not an integer from 0")
        if attempt is not None and not (isinstance(attempt, str) and is_valid_run_id(attempt)):
            raise ValueError(f"{where}.attempt {attempt!r} is outside the ss11a uuid4 grammar")
        if not isinstance(entry.get("cause"), (str, type(None))):
            raise ValueError(f"{where}.cause is {entry.get('cause')!r}, not text")
        if "protects_stop" in entry and (
            entry["protects_stop"] is not True
            or attempt is None
            or entry.get("cause") != UPDATE_STOP
        ):
            raise ValueError(f"{where}.protects_stop must name a first observed update stop")
    held = intent.get("filter", [])
    if not isinstance(held, list) or not all(isinstance(name, str) for name in held):
        raise ValueError(f"config intent filter is {held!r}, not a list of job names")
    if not isinstance(intent.get("request_id", ""), str):
        raise ValueError(f"config intent request_id is {intent.get('request_id')!r}, not text")


def _utc(value: str, field: str) -> datetime:
    """`value` read as an ISO 8601 instant and converted to naive UTC, or ValueError naming
    `field`: a value with a zone and no UTC instant (one near the calendar's ends) is no more
    a time than one that does not parse (DL-585)."""
    parsed = _parsed(value, field)
    try:
        return naive_utc(parsed)
    except OverflowError:
        raise ValueError(f"{field} {value!r} has no UTC instant") from None


def _timestamp(value: object, field: str) -> str:
    """`value`, a string that reads as an ISO 8601 instant, or ValueError naming `field`."""
    if not isinstance(value, str):
        raise ValueError(f"{field} is {value!r}, not an ISO 8601 timestamp")
    _parsed(value, field)
    return value


def check_plan(body: Mapping[str, Any]) -> None:
    """A `follow_up` plan's kind and its one step, as the engine carries the step out, refused
    by name (DL-426, DL-585). A `none` plan has no step; each other plan has the one step its
    kind names (`STEP_OF_PLAN`). A `dispatch` step has exactly its five fields: the
    replacement's run id in the ss11a grammar, its ordinal from 2 (it follows an attempt), an
    environment of text whose `DSL41_SCHEDULED_AT` is a timestamp, and the text of the stop or
    exit it follows. A `feed` or `hold` step has its payload alone: a STATUS payload the input
    schema takes (`fresh_event`), naming the plan's job and run number, with `hold: true` on a
    hold and none on a feed. A hold plan's evidence is an object."""
    plan = body.get("plan")
    if plan not in PLANS:
        raise EngineError(f"follow-up plan {plan!r}: this binary knows {sorted(PLANS)}")
    steps = body.get("steps", [])
    # follow_up_plan emits one effect, or none for plan none (DL-426).
    count = 0 if plan == "none" else 1
    if not isinstance(steps, list) or len(steps) != count:
        raise EngineError(f"follow_up plan {plan!r} must have exactly {count} steps")
    if "evidence" in body:
        evidence = body["evidence"]
        if not isinstance(evidence, dict) or evidence.get("kind") not in OUTCOMES:
            raise EngineError(f"follow_up plan evidence {evidence!r} names no interruption kind")
    if "stop_cause" in body and body["stop_cause"] not in (ORACLE_KILL, UPDATE_STOP):
        raise ValueError("follow_up plan stop_cause does not name an accepted first stop")
    if "time_before_terminal" in body:
        if plan not in ("complete", "hold") or "stop_cause" in body:
            raise ValueError(
                "follow_up time_before_terminal requires a terminal plan without a first stop"
            )
        _naive(body["time_before_terminal"], "time_before_terminal")
    for step in steps:
        _check_step(step, STEP_OF_PLAN[plan], body.get("job"), body.get("run_number"))


def _check_step(step: object, kind: str, job: object, run: object) -> None:
    """One plan step (`check_plan`)."""
    if not isinstance(step, dict) or step.get("step") != kind:
        found = step.get("step") if isinstance(step, dict) else step
        raise EngineError(f"follow_up step {found!r}: this plan's one step is {kind!r}")
    if kind == "dispatch":
        env = step.get("env")
        if not isinstance(env, dict) or not isinstance(env.get("DSL41_SCHEDULED_AT"), str):
            raise EngineError("version-28 replacement env lacks DSL41_SCHEDULED_AT (DL-447)")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in env.items()):
            raise EngineError("replacement env holds a name or a value that is not text")
        _parsed(env["DSL41_SCHEDULED_AT"], "replacement env DSL41_SCHEDULED_AT")
        attempt, ordinal = step.get("attempt"), step.get("ordinal")
        if not isinstance(attempt, str) or not is_valid_run_id(attempt):
            raise EngineError(
                f"replacement run id {attempt!r} is outside the ss11a uuid4 grammar (DL-118)"
            )
        if not is_wire_int(ordinal) or ordinal < 2:
            raise EngineError(f"replacement ordinal {ordinal!r}: a replacement's is from 2")
        if not isinstance(step.get("after"), str):
            raise EngineError(f"replacement after {step.get('after')!r} is not text")
        if set(step) != _DISPATCH_STEP:
            raise EngineError(
                f"dispatch step fields {sorted(step)}: it has {sorted(_DISPATCH_STEP)}"
            )
        return
    if set(step) != _STATUS_STEP:
        raise EngineError(f"{kind} step fields {sorted(step)}: it has {sorted(_STATUS_STEP)}")
    payload = step["payload"]
    if not isinstance(payload, dict):
        raise EngineError(f"{kind} step payload {payload!r} is not an object")
    if not isinstance(job, str) or payload.get("job") != job:
        raise EngineError(f"{kind} step payload job {payload.get('job')!r}: the plan's is {job!r}")
    if (
        not is_wire_int(run)
        or not is_wire_int(payload.get("run_number"))
        or payload.get("run_number") != run
    ):
        raise EngineError(
            f"{kind} step payload run_number {payload.get('run_number')!r}: the plan's is {run!r}"
        )
    if (payload.get("hold") is True) != (kind == "hold") or (kind == "feed" and "hold" in payload):
        raise EngineError(f"{kind} step payload hold {payload.get('hold')!r}")
    if kind == "hold" and payload.get("status") != "FAILURE":
        # the interruption hold is one FAILURE transition (`runner_attempts.HOLD_INPUT`)
        raise EngineError(f"hold step payload status {payload.get('status')!r}: a hold is FAILURE")
    fresh_event(Event(at=_ANY_INSTANT, kind="STATUS", payload=payload))


def check_restart_boxes(intent: Mapping[str, Any]) -> None:
    """Refuse a `config intent` whose `restart_boxes` is present and not `[]`. An update restarts
    no box, so an intent that names box roots, a sorted list of unique names, is retired and
    refused by name (DL-562); any other value is malformed (DL-489). An absent key names no
    root."""
    roots = intent.get("restart_boxes", [])
    if isinstance(roots, list) and not roots:
        return
    if (
        isinstance(roots, list)
        and all(isinstance(name, str) for name in roots)
        and roots == sorted(set(roots))
    ):
        raise EngineError(
            f"config intent restart_boxes {roots!r}: an update that restarts a box is retired"
            " (DL-562); this build restarts no box and completes no such update"
        )
    raise EngineError("config intent restart_boxes must be a sorted list of unique names (DL-489)")


def _check_drop(body: Mapping[str, Any]) -> None:
    """The wire record of an input refused before admission (DL-89, DL-585)."""
    _naive(body.get("at"), "drop at")
    kind, payload, reason = body.get("kind"), body.get("payload"), body.get("reason")
    if not isinstance(kind, str) or not kind:
        raise ValueError("drop kind must be nonempty text")
    if not isinstance(payload, Mapping):
        raise ValueError("drop payload must be an object")
    if not isinstance(reason, str):
        raise ValueError("drop reason must be text")
    if kind == "STARTJOB" and not (isinstance(job := payload.get("job"), str) and job):
        raise ValueError("STARTJOB drop must name its job")


def check_record(record: Record) -> None:
    """Refuse, by name, a record this binary does not know: a kind outside `KINDS`, an engine
    event outside `ENGINE_EVENTS`, an outcome outside `OUTCOMES`, a plan outside `PLANS`
    (protocol-evolution: an unknown kind refuses by name). The writer checks before the append
    and every reader before it acts on the record."""
    kind, body = record.kind, record.payload
    if kind == "drop":
        _check_drop(body)
    if kind == "config" and body.get("event") == "intent":
        check_restart_boxes(body)
    if kind == "engine" and body.get("event") == "attempt_stop_accepted":
        job, run, attempt = body.get("job"), body.get("run_number"), body.get("attempt")
        if (
            not isinstance(job, str)
            or not job
            or not is_wire_int(run)
            or run < 1
            or not is_wire_int(body.get("input_index"))
            or body["input_index"] < 1
            or not isinstance(attempt, str)
            or not is_valid_run_id(attempt)
            or body.get("cause") != ORACLE_KILL
        ):
            raise ValueError("invalid accepted stop identity")
        signals = body.get("signals")
        if signals is not None:
            fresh_event(
                Event(
                    at=record.at_utc, kind="KILLJOB", payload={"job": job, "kill_signals": signals}
                )
            )
    if kind == "decision" or (kind == "config" and body.get("event") == "applied"):
        if "schedule_halts" in body or "schedule_faults" in body:
            read_faults(body)
    if kind == "dispatch":
        check_dispatch(body)
    if kind == "follow_up" and body.get("event") == "plan":
        check_plan(body)
    if kind not in KINDS:
        raise EngineError(f"record kind {kind!r}: this binary knows {sorted(KINDS)}")
    if kind == "engine" and body.get("event") not in ENGINE_EVENTS:
        raise EngineError(
            f"engine record {body.get('event')!r}: this binary knows {sorted(ENGINE_EVENTS)}"
        )
    if kind == "config" and body.get("event") not in CONFIG_EVENTS:
        raise EngineError(
            f"config record {body.get('event')!r}: this binary knows {sorted(CONFIG_EVENTS)}"
        )
    if kind == "outcome" and body.get("outcome") not in OUTCOMES:
        raise EngineError(f"outcome {body.get('outcome')!r}: this binary knows {sorted(OUTCOMES)}")


# ---- one `subscribe` feed as a statechart (control-protocol ss5, DL-267)
#
# `SUBSCRIPTION` is the declaration (docs/statechart-engine.md). The engine owns the one
# `Executor`; the control server hands it to `Journal.subscribe`, and the instance starts there,
# in `backfill`, as the feed joins the fan-out. Its key and data are the `Subscription`, which
# keeps the tier's record: the queue, the backlog bytes, the budget and the overflow reason.
#
# The posters are the journal's fan-out (`append`, from `_publish`) and the subscribe handler
# (`backfill_sent` after a backfill without refusal, and `stream_ends` from its `finally`,
# through `Journal.unsubscribe`). Rows `subscription.02` and `.04` have no guard and no action;
# their notes say when the handler posts. The buffer is bounded in both phases: `append` reads
# the same rows in `backfill` and `live`, and nothing is deferred.
#
# `removed` and `closed` are final, and the tier forgets the instance in the call that made it
# final, so nothing posts to it there; a final state ignores every event (statechart-engine
# ss10, DL-380). A gap in the chart is a `StatechartError`, which stops the engine with exit 7
# (statechart-engine ss5).

#: A record was appended and fanned out. Its payload is an `Offer`.
APPEND: Final = "append"
#: The handler sent the backfill without a refusal and now reads the live queue.
BACKFILL_SENT: Final = "backfill_sent"
#: The feed's stream ended while the feed was in the fan-out.
STREAM_ENDS: Final = "stream_ends"
#: The intent of an overflow: the journal takes the feed out of its fan-out,
#: and tells the owner once every other feed has the record (DL-267).
LEAVE_FAN_OUT: Final = "leave the fan-out, then tell the owner"

#: Where a feed can be: the leaf states of `SUBSCRIPTION`.
FEED_STATES: Final = frozenset({"backfill", "live", "removed", "closed"})
_FEED_FINALS: Final = frozenset({"removed", "closed"})


@dataclass(frozen=True)
class Offer:
    """One appended record for a feed, and the size of its stream line in bytes."""

    record: dict[str, Any]
    size: int


# -- the guards. Each docstring is its rows' prose.


def _fits(ctx: Context) -> bool:
    """The record fits: the backlog is empty, or the backlog plus the record
    stays within the budget. An empty backlog takes one record of any size, so
    one record larger than the budget delays the feed and does not remove it
    (DL-267)."""
    feed: Subscription = ctx.data
    offer: Offer = ctx.event.payload
    return not feed.backlog_bytes or feed.backlog_bytes + offer.size <= feed.budget


def _overflows(ctx: Context) -> bool:
    """The record does not fit: the backlog holds a record, and the backlog
    plus this one would pass the budget (DL-267)."""
    return not _fits(ctx)


# -- the actions


def _enqueue(ctx: Context) -> None:
    """Queue the record and count its bytes against the budget. Memory only:
    the queue has no count limit, so this never blocks."""
    feed: Subscription = ctx.data
    offer: Offer = ctx.event.payload
    feed._queue.put_nowait((offer.record, offer.size))
    feed.backlog_bytes += offer.size


def _drop_backlog(ctx: Context) -> Effects:
    """Record why, and drop the backlog. The journal then takes the feed out
    of its fan-out and, once every other feed has the record, tells the owner,
    which ends the stream (DL-267)."""
    feed: Subscription = ctx.data
    offer: Offer = ctx.event.payload
    feed.overflow = (
        f"subscriber backlog of {feed.backlog_bytes} bytes cannot take a"
        f" {offer.size}-byte record within the {feed.budget}-byte budget"
    )
    while not feed._queue.empty():
        feed._queue.get_nowait()
    feed.backlog_bytes = 0
    return Effects(intents=(LEAVE_FAN_OUT,))


#: One `subscribe` feed (control-protocol ss5), one instance per subscription.
SUBSCRIPTION: Final = Statechart(
    name="subscription",
    root=State(
        "feed",
        regions=(
            Region(
                "phase",
                "open",
                (
                    State(
                        "open",
                        regions=(Region("phase", "backfill", (State("backfill"), State("live"))),),
                    ),
                    State("removed", final=True),
                    State("closed", final=True),
                ),
            ),
        ),
    ),
    rows=(
        Row(
            "subscription.02",
            "backfill",
            BACKFILL_SENT,
            "live",
            cite="control-protocol ss5, DL-45, DL-135",
            note=(
                "The handler posts it once the backfill went out without a refusal;"
                " with no `since` there is nothing to send. The handler then sends"
                " the queued live records past the seam."
            ),
        ),
        Row(
            "subscription.03",
            "open",
            APPEND,
            "removed",
            guard="overflows",
            action="drop_backlog",
            cite="control-protocol ss5, DL-267",
        ),
        Row(
            "subscription.04",
            "open",
            STREAM_ENDS,
            "closed",
            cite="control-protocol ss5, PR-03, period-model ss11",
            note=(
                "The client is gone, a refusal went on the stream, the lineage was"
                " lost, or the handler was cancelled. The journal has already taken"
                " the feed out of its fan-out."
            ),
        ),
        Row(
            "subscription.05",
            "open",
            APPEND,
            guard="fits",
            action="enqueue",
            kind="internal",
            cite="control-protocol ss5, DL-267",
        ),
    ),
    guards={"fits": _fits, "overflows": _overflows},
    actions={"enqueue": _enqueue, "drop_backlog": _drop_backlog},
    clock="logical",
    exclusions=(
        Exclusion(
            "live",
            BACKFILL_SENT,
            "the handler posts backfill_sent once, after the ack and the backfill, with no"
            " await between its last send and the post; one out of order raises"
            " UnhandledEvent, which the chart's own test pins",
        ),
    ),
)


class Subscription:
    """One live feed of ss10 `subscribe`: the records appended since it began, in append order,
    under a byte budget (control-protocol ss5, DL-267). The owner sets the budget; the journal
    enforces it.

    It is the tier's record of one `SUBSCRIPTION` instance, and the instance's key. `offer`,
    `go_live` and `close` post the chart's events and the rows decide: a record enters an empty
    backlog, otherwise only if the backlog plus the record stays within the budget, so the
    backlog never holds more than the budget or one record, whichever is larger. A refused
    record removes the feed: the journal drops the backlog, then tells the owner why. The append
    it came from has already succeeded, and only a `StatechartError` can raise into it.

    `state` is the instance's active leaf; once the instance is final the tier forgets it and
    `state` keeps the final state it rested in."""

    def __init__(
        self, machines: Executor, budget: int, on_overflow: Callable[[str], None] | None
    ) -> None:
        self.budget = budget
        self.backlog_bytes = 0
        #: why the journal removed this feed, or None while it is live
        self.overflow: str | None = None
        self._on_overflow = on_overflow
        self._queue: asyncio.Queue[tuple[dict[str, Any], int]] = asyncio.Queue()
        #: the engine's executor, which holds this feed's instance
        self._machines = machines
        #: the final state the instance rested in, once it is forgotten
        self._rested: str | None = None
        machines.start(self, SUBSCRIPTION, self)
        machines.run()

    @property
    def state(self) -> str:
        if self._rested is not None:
            return self._rested
        (leaf,) = self._machines.active(self) & FEED_STATES
        return leaf

    def _post(self, name: str, payload: object = None) -> Outcome:
        """Post one event and answer its microstep. An instance that the row
        made final is forgotten at once."""
        (outcome,) = self._machines.dispatch(self, ChartEvent(name, payload))
        active = self._machines.active(self)
        if active & _FEED_FINALS:
            (self._rested,) = active & _FEED_FINALS
            self._machines.forget(self)
        return outcome

    def go_live(self) -> None:
        """The backfill is sent: the handler now reads the live queue."""
        self._post(BACKFILL_SENT)

    def close(self) -> None:
        """The stream ended and the feed left the fan-out."""
        self._post(STREAM_ENDS)

    def offer(self, record: dict[str, Any], size: int) -> bool:
        """Offer one record of `size` encoded bytes: True when the feed took it, False when the
        record removed the feed. Never blocks and never raises QueueFull; the rows check the
        budget."""
        return LEAVE_FAN_OUT not in self._post(APPEND, Offer(record, size)).intents

    def tell_owner(self) -> None:
        """Hand an overflowed feed's reason to its owner. Best effort: the append behind it is
        durable and the other feeds have their record, so an owner that raises, or a stderr that
        cannot take the report, changes nothing. A `StatechartError` is not contained: it stops
        the engine (statechart-engine ss5)."""
        if self._on_overflow is None or self.overflow is None:
            return
        try:
            self._on_overflow(self.overflow)
        except StatechartError:
            raise
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            best_effort_report(f"dsl41: subscriber overflow handler failed: {exc!r}")

    async def get(self) -> dict[str, Any]:
        record, size = await self._queue.get()
        self.backlog_bytes -= size
        return record

    def get_nowait(self) -> dict[str, Any]:
        record, size = self._queue.get_nowait()
        self.backlog_bytes -= size
        return record

    def empty(self) -> bool:
        return self._queue.empty()


def best_effort_report(line: str) -> None:
    """One line on stderr, or nothing. For reports made after a durable
    append, where a closed or broken stderr must not become the append's
    failure (control-protocol ss5, DL-267)."""
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001, S110 -- a report that cannot be made is dropped
        pass


def best_effort(what: str, step: Callable[[], object]) -> None:
    """Run `step`, a close on the way out of a decided start or run. A raise is one line on
    stderr naming `what`, and the outcome already decided stands (DL-581)."""
    try:
        step()
    except Exception as exc:  # noqa: BLE001 -- the decided outcome stands; the line reports it
        best_effort_report(f"dsl41: {what} failed: {exc!r}")


# ---------------------------------------------------------------- the wire


def wire_record(record: Record) -> dict[str, Any] | None:
    """`record` in the shape control-protocol ss5 sends it, or None for a kind the wire does not
    carry. The projection is the one place a store kind meets a wire name (module docstring).
    A record of a kind this binary does not know is refused by name (`check_record`)."""
    check_record(record)
    return _project(record)


def _project(record: Record) -> dict[str, Any] | None:
    """`wire_record` of a record whose check has passed."""
    body = dict(record.payload)
    kind = record.kind
    if kind == "input":
        wire: dict[str, Any] = {
            "rec": "input" if body.get("kind") is not None else "advance",
            "seq": body["index"],
        }
        wire |= {key: value for key, value in body.items() if key != "index"}
        return wire
    if kind == "decision":
        return {
            "rec": "decision",
            "index": body["index"],
            "request_id": body["request_id"],
            "decision": body["decision"],
            "reason": body.get("reason"),
            "code": body.get("code"),
            "revisions": body.get("revisions") or {},
            "legacy_batch": False,
            **{
                key: body[key]
                for key in (
                    "schedule_settlements",
                    "schedule_halts",
                    "schedule_faults",
                    "schedule_release",
                    "stop_noop",
                )
                if key in body
            },
        }
    if kind == "dispatch":
        wire = {
            "rec": "dispatch",
            "job": body["job"],
            "run_number": body["run_number"],
            "run_id": body["attempt"],
            "run_dir": body.get("spool"),
            "started_at": body["started_at"],
            "rev": body["rev"],
        }
        if "after" in body:
            wire["after"] = body["after"]  # a replacement attempt's (DL-426)
        return wire
    if kind in ("drop", "preflight"):
        return {"rec": kind, **body}
    if kind == "config" and body.get("event") == "intent" and isinstance(body.get("stop"), list):
        owners = [
            _stop_fact(entry, phase="stopping", cause=entry["cause"])
            for entry in body["stop"]
            if entry.get("protects_stop")
        ]
        if owners:
            return _stop_projection(owners, waiting=True)
    if (
        kind == "follow_up"
        and body.get("event") == "plan"
        and body.get("plan") in ("rerun", "none")
        and (cause := body.get("stop_cause")) is not None
    ):
        return _stop_projection([_stop_fact(body, phase="terminal", cause=cause)], waiting=False)
    if kind == "config" and body.get("event") == "applied":
        # the segment's own keys: an update's application details stay in the store, but for the
        # attempts it owes and the globals it sets, which a replay of the segment makes (DL-564,
        # DL-579)
        segment: dict[str, Any] = {"rec": "segment"}
        segment |= {key: body[key] for key in SEGMENT_KEYS if key in body}
        for key in (
            "schedule_revisions",
            "schedule_settlements",
            "schedule_halts",
            "schedule_faults",
        ):
            if key in body:
                segment[key] = body[key]
        for key in ("woken", "seeded"):
            if body.get(key):
                segment[key] = list(body[key])
        return segment
    return None


def _stop_fact(
    body: Mapping[str, Any], *, phase: Literal["stopping", "terminal"], cause: str | None
) -> ProtectedRun:
    return ProtectedRun(
        job=body["job"],
        run_number=body["run_number"],
        attempt=body["attempt"],
        phase=phase,
        stop_cause=cause,
    )


def _stop_projection(owners: Sequence[ProtectedRun], *, waiting: bool) -> dict[str, Any]:
    return {
        "rec": "job_stop",
        "waiting": waiting,
        "owners": [owner.model_dump(mode="json") for owner in owners],
    }


def _read_stop_projection(record: Mapping[str, Any]) -> tuple[tuple[ProtectedRun, ...], bool]:
    waiting = record["waiting"]
    owners = tuple(ProtectedRun.model_validate(value) for value in record["owners"])
    if type(waiting) is not bool or any(
        fact.stop_cause is None or fact.phase != ("stopping" if waiting else "terminal")
        for fact in owners
    ):
        raise ValueError("job stop projection disagrees with its first-stop facts")
    return owners, waiting


def _project_stop_owners(
    oracle: Oracle, owners: Iterable[ProtectedRun], affected: Iterable[ProtectedRun]
) -> None:
    store = oracle.store
    matching = {
        fact.job
        for fact in affected
        if (row := store.job.get(fact.job)) is not None and row.run_number == fact.run_number
    }
    if matching:
        store.begin_input()
        store.project_stop_eligibility(owners, affected=matching)
        store.commit_input()


def _wire_size(wire: Mapping[str, Any]) -> int:
    """The bytes of `wire` as one stream line, as the control server encodes it."""
    return len(json.dumps(wire, sort_keys=True).encode("utf-8")) + 1


def _check_replay(record: Record, wire: dict[str, Any] | None, inputs: dict[Any, Any]) -> None:
    """Run these readers of the replay and the restart on `record` before it is committed, so a
    record one of them refuses is not (DL-584): an input as the attempt it admitted and the event
    its kind names;
    a decision as its result, with its fingerprint (the exact retry's lookup), naming the index
    and request of an input before it in the batch (`inputs`: index -> request id), as an
    attempt and its decision are one transaction; a dispatch as the run id it names; a segment
    as the rev and the instant an update swaps at, and its `woken` and `seeded` names as text;
    an update intent's stop entries as the restart's `admitted_of` reads them."""
    body = record.payload
    rec = None if wire is None else wire["rec"]
    if wire is not None and rec in ("input", "advance"):
        attempt = _attempt_of(wire)
        assert attempt is not None  # an input or an advance is an attempt
        attempt.event()
        inputs[attempt.index] = attempt.request_id
    elif wire is not None and rec == "decision":
        result = _result_of(wire)
        str(body["fingerprint"])
        if inputs.get(result.index) != result.request_id:
            raise ValueError(
                f"decision {result.index} for request {result.request_id!r} follows no input of"
                " that index and request in its transaction"
            )
    elif wire is not None and rec == "dispatch":
        dispatched_runs([wire])
    elif record.kind == "engine" and body.get("event") == "attempt_stop_accepted":
        if body["input_index"] not in inputs:
            raise ValueError("accepted stop follows no input of that index in its transaction")
    elif wire is not None and rec == "segment":
        int(wire["rev"])
        datetime.fromisoformat(wire["at"])
        for key in ("woken", "seeded"):
            if not all(isinstance(name, str) for name in wire.get(key, ())):
                raise TypeError(f"segment {key} names are not all text")
        changed_jobs(body)
    elif record.kind == "config" and body.get("event") == "intent":
        check_intent(body)


def changed_jobs(body: Mapping[str, Any]) -> list[str]:
    """The jobs a `config applied` record names changed (`runner_update.application_body`),
    which a file watch taken up at a restart reads (DL-566): a list of names, none when the key
    is absent, or ValueError (DL-585)."""
    changed = body.get("changed", [])
    if not isinstance(changed, list) or not all(isinstance(job, str) for job in changed):
        raise ValueError(f"config applied changed is {changed!r}, not a list of job names")
    return changed


# ---------------------------------------------------------------- the open table


@dataclass(frozen=True)
class OpenAttempt:
    """A dispatched attempt the store has not closed: no `outcome` yet."""

    attempt: str
    job: str
    run_number: int
    ordinal: int
    spool: str | None
    seq: int
    started_at: str
    env: dict[str, str] = field(default_factory=dict)
    #: the replaced stop cause or `exit N` for a retried failure, None first (DL-485)
    after: str | None = None
    #: the cause of the stop this attempt was taking when the engine left it unsettled
    #: (`engine_stop`, `update_stop`, `oracle_kill`), from the drain's and the shutdown's
    #: records; the restart adopts the attempt with it (DL-426)
    stop: str | None = None
    dispatch: dict[str, Any] = field(default_factory=dict)
    protects_stop: bool = False


def accepted_stop_record(
    attempt: OpenAttempt, signals: tuple[int, ...] | None, at: datetime, index: int
) -> Record:
    return Record(
        at,
        "engine",
        None,
        None,
        {
            "event": "attempt_stop_accepted",
            "at": at.isoformat(),
            "job": attempt.job,
            "run_number": attempt.run_number,
            "attempt": attempt.attempt,
            "input_index": index,
            "cause": ORACLE_KILL,
            "signals": None if signals is None else list(signals),
        },
    )


@dataclass(frozen=True)
class PendingDispatch:
    """A start decision with no `dispatch` yet: the run it starts and its invocation instant."""

    seq: int
    job: str
    run_number: int
    scheduled_at: str


def _pending(seq: object, job: object, run_number: object, scheduled_at: object) -> PendingDispatch:
    """A pending start as the open table holds it, from a `dispatch_pending` record or a
    snapshot, or ValueError naming the field (DL-585): its seq and run number are integers from
    1, its job a name, and its instant a timestamp, which the start's invocation names."""
    if not is_wire_int(seq) or seq < 1:
        raise ValueError(f"pending seq is {seq!r}, not an integer from 1")
    if not isinstance(job, str) or not job:
        raise ValueError(f"pending job is {job!r}, not a job name")
    if not is_wire_int(run_number) or run_number < 1:
        raise ValueError(f"pending run_number is {run_number!r}, not an integer from 1")
    return PendingDispatch(seq, job, run_number, _timestamp(scheduled_at, "pending scheduled_at"))


@dataclass
class OpenPlan:
    """A follow-up plan whose one effect is not done (DL-426). `done` stays empty and keeps the
    snapshot's shape (DL-428)."""

    seq: int
    attempt: str
    job: str
    run_number: int
    plan: str
    steps: list[dict[str, Any]]
    done: dict[int, int | None] = field(default_factory=dict)
    #: the end its `outcome` record holds (the wrapper's, or the completion's instant), which a
    #: restart stamps the plan's steps with; None when the outcome holds none
    ended: str | None = None
    stop_cause: str | None = None
    time_before_terminal: str | None = None

    def terminal(self) -> OwedTerminal:
        payload = dict(self.steps[0]["payload"])
        if self.ended is not None:
            payload["ended_at"] = self.ended
        return OwedTerminal(attempt=self.attempt, seq=self.seq, payload=payload)


def _open_plan(seq: int, body: Mapping[str, Any], ended: object) -> OpenPlan:
    """A plan with its one step not done, from a `follow_up` record whose check passed
    (`check_plan`) or a snapshot's, or ValueError naming the field (DL-585): its seq and run
    number are integers from 1, its attempt and job are text, and its end is a timestamp or
    none, which the restart's feed reads."""
    attempt, job, run_number = body["attempt"], body["job"], body["run_number"]
    if not is_wire_int(seq) or seq < 1:
        raise ValueError(f"plan seq is {seq!r}, not an integer from 1")
    if not isinstance(attempt, str) or not isinstance(job, str):
        raise ValueError(f"plan attempt {attempt!r} or job {job!r} is not text")
    if not is_wire_int(run_number) or run_number < 1:
        raise ValueError(f"plan run_number is {run_number!r}, not an integer from 1")
    end = None if ended is None else _naive(ended, "plan ended")
    steps = [dict(step) for step in body["steps"]]
    before = body.get("time_before_terminal")
    return OpenPlan(
        seq,
        attempt,
        job,
        run_number,
        str(body["plan"]),
        steps,
        ended=end,
        stop_cause=body.get("stop_cause"),
        time_before_terminal=None if before is None else _naive(before, "time_before_terminal"),
    )


def _protected_runs(
    attempts: Iterable[OpenAttempt],
    plans: Iterable[OpenPlan],
) -> tuple[ProtectedRun, ...]:
    stopping = (
        ProtectedRun(
            job=a.job,
            run_number=a.run_number,
            attempt=a.attempt,
            phase="stopping",
            stop_cause=a.stop if a.protects_stop else None,
        )
        for a in attempts
        if a.stop is not None
    )
    terminal = (
        ProtectedRun(
            job=p.job,
            run_number=p.run_number,
            attempt=p.attempt,
            phase="terminal",
            stop_cause=p.stop_cause,
            time_before_terminal=(
                datetime.fromisoformat(p.time_before_terminal)
                if p.time_before_terminal is not None
                else None
            ),
        )
        for p in plans
        if p.plan in ("complete", "hold")
    )
    return tuple(sorted((*terminal, *stopping), key=lambda fact: (fact.job, fact.run_number)))


class OpenTable:
    """What the store's records leave open: attempts with no outcome, pending dispatches, and
    plans with an unfinished step. It is a fold over the records in seq order, so the snapshot
    carries it and startup rebuilds it from the records after the snapshot (spec-wiring 1b)."""

    def __init__(self) -> None:
        self.attempts: dict[str, OpenAttempt] = {}
        #: Each job's latest dispatched attempt, including closed runs (DL-447).
        self.dispatches: dict[str, dict[str, Any]] = {}
        self.pending: dict[int, PendingDispatch] = {}
        self.plans: dict[str, OpenPlan] = {}
        #: Applied changes that still affect an open watch after the v29 journal cut (DL-594).
        self.watch_changes: dict[str, int] = {}
        #: the update in STOPPING: its `config intent` record's body with the record's seq, until
        #: a `config applied` names its token (the restart resumes it); None when no update stops
        self.update: dict[str, Any] | None = None
        #: the end of the outcome just noted, which the plan committed with it carries
        self._ended: dict[str, str | None] = {}
        self._ended_owner: OpenAttempt | None = None

    def note(self, seq: int, record: Record) -> None:
        """Fold one record at `seq`, after its check: staged, then installed (DL-584)."""
        check_record(record)
        staged = _OpenStage(self)
        staged.fold(seq, record)
        staged.install()

    def floor(self) -> int | None:
        """The oldest seq a record the table refers to holds, or None when nothing is open. The
        pruner never reaches below it."""
        seqs = [a.seq for a in self.attempts.values()]
        seqs += list(self.pending)
        seqs += [p.seq for p in self.plans.values()]
        if self.update is not None:
            seqs.append(int(self.update["seq"]))
        return min(seqs, default=None)

    def protected_runs(self) -> tuple[ProtectedRun, ...]:
        return _protected_runs(self.attempts.values(), self.plans.values())

    def terminal_for(self, job: str, run: int) -> OwedTerminal | None:
        candidates = [
            plan
            for plan in self.plans.values()
            if (plan.job, plan.run_number) == (job, run) and plan.plan in ("complete", "hold")
        ]
        if len(candidates) > 1:
            raise StatechartError(f"{job}.{run}: multiple unfinished terminal steps")
        return candidates[0].terminal() if candidates else None

    def _stop_owner_hash(self) -> str | None:
        attempts = [
            (a.attempt, a.job, a.run_number, a.stop)
            for a in self.attempts.values()
            if a.protects_stop
        ]
        plans = [
            (p.attempt, p.job, p.run_number, p.plan, p.stop_cause, p.time_before_terminal)
            for p in self.plans.values()
            if p.stop_cause is not None or p.time_before_terminal
        ]
        return hash_over([sorted(attempts), sorted(plans)]) if attempts or plans else None

    def to_payload(self) -> dict[str, Any]:
        """The table as the snapshot holds it: three lists, each in seq order."""
        body = {
            "dispatches": {job: dict(body) for job, body in self.dispatches.items()},
            "attempts": [
                {
                    "attempt": a.attempt,
                    "job": a.job,
                    "run_number": a.run_number,
                    "ordinal": a.ordinal,
                    "spool": a.spool,
                    "seq": a.seq,
                    "started_at": a.started_at,
                    "env": dict(a.env),
                    "after": a.after,
                    "stop": a.stop,
                    "dispatch": dict(a.dispatch),
                    **({"protects_stop": True} if a.protects_stop else {}),
                }
                for a in sorted(self.attempts.values(), key=lambda a: a.seq)
            ],
            "pending": [
                {
                    "seq": p.seq,
                    "job": p.job,
                    "run_number": p.run_number,
                    "scheduled_at": p.scheduled_at,
                }
                for p in sorted(self.pending.values(), key=lambda p: p.seq)
            ],
            "plans": [
                {
                    "seq": p.seq,
                    "attempt": p.attempt,
                    "job": p.job,
                    "run_number": p.run_number,
                    "plan": p.plan,
                    "steps": [dict(step) for step in p.steps],
                    "done": [[step, seq] for step, seq in sorted(p.done.items())],
                    "ended": p.ended,
                    **({"stop_cause": p.stop_cause} if p.stop_cause is not None else {}),
                    **(
                        {"time_before_terminal": p.time_before_terminal}
                        if p.time_before_terminal is not None
                        else {}
                    ),
                }
                for p in sorted(self.plans.values(), key=lambda p: p.seq)
            ],
        }
        body["dispatch_hash"] = hash_over(
            {
                "dispatches": body["dispatches"],
                "attempts": [
                    a.dispatch for a in sorted(self.attempts.values(), key=lambda a: a.seq)
                ],
            }
        )
        if (stop_owner_hash := self._stop_owner_hash()) is not None:
            body["stop_owner_hash"] = stop_owner_hash
        watch_changes = {
            attempt.job: last
            for attempt in self.attempts.values()
            if (last := self.watch_changes.get(attempt.job, 0)) > attempt.seq
        }
        if watch_changes:
            body["watch_changes"] = watch_changes
        return body

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> OpenTable:
        table = cls()
        if payload["dispatch_hash"] != hash_over(
            {
                "dispatches": payload["dispatches"],
                "attempts": [a["dispatch"] for a in payload.get("attempts", ())],
            }
        ):
            raise ValueError("invalid version-28 dispatch snapshot hash")
        held = payload["dispatches"]
        if not isinstance(held, dict):
            raise ValueError("invalid version-28 snapshot dispatches")
        for job, body in held.items():
            check_dispatch(body)
            if body["job"] != job or not is_wire_int(body["seq"]) or body["seq"] < 1:
                raise ValueError("invalid version-28 snapshot dispatch identity")
            _check_dispatch_seq(body, body["seq"])
            table.dispatches[job] = dict(body)
        for a in payload.get("attempts") or ():
            body = a["dispatch"]
            check_dispatch(body)
            _check_dispatch_seq(body, a["seq"])
            if any(
                a[key] != body[key]
                for key in (
                    "attempt",
                    "job",
                    "run_number",
                    "ordinal",
                    "spool",
                    "seq",
                    "started_at",
                    "env",
                )
            ):
                raise ValueError("snapshot attempt disagrees with its dispatch")
            protected = a.get("protects_stop", False)
            if type(protected) is not bool or (
                protected and a.get("stop") not in (ORACLE_KILL, UPDATE_STOP)
            ):
                raise ValueError("snapshot attempt protects_stop names no accepted first stop")
            latest = table.dispatches[a["job"]]
            if (
                latest["run_number"] == a["run_number"]
                and latest["first_dispatch_seq"] != body["first_dispatch_seq"]
            ):
                raise ValueError("snapshot attempt disagrees with retained S")
            table.attempts[a["attempt"]] = OpenAttempt(
                attempt=a["attempt"],
                job=a["job"],
                run_number=a["run_number"],
                ordinal=a["ordinal"],
                spool=a["spool"],
                seq=a["seq"],
                started_at=a["started_at"],
                env=dict(a["env"]),
                after=a.get("after"),
                stop=a.get("stop"),
                dispatch=dict(body),
                protects_stop=protected,
            )
        for p in payload.get("pending") or ():
            table.pending[p["seq"]] = _pending(
                p["seq"], p["job"], p["run_number"], p["scheduled_at"]
            )
        for p in payload.get("plans") or ():
            check_plan(p)
            plan = _open_plan(p["seq"], p, p.get("ended"))
            plan.done = {int(step): seq for step, seq in p["done"]}
            table.plans[plan.attempt] = plan
        changes = payload.get("watch_changes", {})
        if not isinstance(changes, dict) or any(
            not is_wire_int(seq)
            or not any(a.job == job and a.seq < seq for a in table.attempts.values())
            for job, seq in changes.items()
        ):
            raise ValueError("snapshot watch change names no earlier open attempt")
        table.watch_changes = dict(changes)
        if payload.get("stop_owner_hash") != table._stop_owner_hash():
            raise ValueError("snapshot first stop owner hash disagrees with its open work")
        return table


class _Staged[K, V]:
    """The keys of one table that a batch's records change, staged over the table in the order
    they change, so each record reads the effect of those before it. The table itself is left
    as it is until `install` replays the changes in that order (DL-584). A table's values are
    never None, so None marks a removed key."""

    def __init__(self, table: dict[K, V]) -> None:
        self._table = table
        self._changes: list[tuple[K, V | None]] = []
        self._latest: dict[K, V | None] = {}

    def get(self, key: K) -> V | None:
        return self._latest[key] if key in self._latest else self._table.get(key)

    def values(self) -> Iterator[V]:
        for key in self._table.keys() | self._latest.keys():
            if (value := self.get(key)) is not None:
                yield value

    def changed_values(self) -> Iterator[V]:
        for key, after in self._latest.items():
            if (before := self._table.get(key)) is not None:
                yield before
            if after is not None:
                yield after

    def __setitem__(self, key: K, value: V | None) -> None:
        self._latest[key] = value
        self._changes.append((key, value))

    def discard(self, key: K) -> None:
        self[key] = None

    def install(self) -> None:
        for key, value in self._changes:
            if value is None:
                self._table.pop(key, None)
            else:
                self._table[key] = value


class _OpenStage:
    """What a batch's records change in an `OpenTable`, staged in seq order and installed after
    the commit (DL-584). `fold` is the table's one fold; it raises on a record's content, and
    `install` only assigns what `fold` computed."""

    def __init__(self, table: OpenTable) -> None:
        self.table = table
        self._omitted_terminal: dict[str, tuple[str, int]] = {}
        self.attempts = _Staged(table.attempts)
        self.dispatches = _Staged(table.dispatches)
        self.pending = _Staged(table.pending)
        self.plans = _Staged(table.plans)
        self.update = table.update
        self._ended = table._ended
        self._ended_owner = table._ended_owner
        self._terminal_payment: tuple[int, str] | None = None
        self._required_payment: tuple[int, str] | None = None

    def check_terminal_payment(self) -> None:
        if self._required_payment is not None:
            seq, attempt = self._required_payment
            raise StopProjectionError(
                f"input record at seq {seq} omitted terminal payment for {attempt}"
            )

    def check_stop_eligibility(self, oracle: Oracle) -> None:
        affected = {
            attempt.job for attempt in self.attempts.changed_values() if attempt.protects_stop
        }
        affected.update(
            plan.job for plan in self.plans.changed_values() if plan.stop_cause is not None
        )
        rows = {job: row for job in affected if (row := oracle.store.job.get(job)) is not None}
        if rows:
            RuntimeState.check_stop_eligibility(
                rows, _protected_runs(self.attempts.values(), self.plans.values())
            )

    def install(self) -> None:
        for staged in (self.attempts, self.dispatches, self.pending, self.plans):
            staged.install()
        self.table.update = self.update
        self.table._ended = self._ended
        self.table._ended_owner = self._ended_owner

    def fold(self, seq: int, record: Record) -> None:
        """The record at `seq`, whose check has passed, folded over what the records before it
        left."""
        body = record.payload
        if record.kind == "input":
            self._check_input_work(seq, body)
        elif record.kind == "dispatch":
            _check_dispatch_seq(body, seq, self.dispatches.get(body["job"]), history=False)
            self.dispatches[str(body["job"])] = {**body, "seq": seq}
            attempt = OpenAttempt(
                attempt=str(body["attempt"]),
                job=str(body["job"]),
                run_number=int(body["run_number"]),
                ordinal=int(body.get("ordinal", 1)),
                spool=body.get("spool"),
                seq=seq,
                started_at=str(body["started_at"]),
                env=dict(body.get("env") or {}),
                after=body.get("after"),
                dispatch={**body, "seq": seq},
            )
            self.attempts[attempt.attempt] = attempt
            if is_wire_int(body.get("discharges")):
                self.pending.discard(body["discharges"])
        elif record.kind == "outcome":
            attempt_id = str(body["attempt"])
            self._ended_owner = self.attempts.get(attempt_id)
            self.attempts.discard(attempt_id)
            self._ended = {attempt_id: outcome_end(body)}
        elif record.kind == "engine" and body.get("event") == "attempt_stop_accepted":
            held = self.attempts.get(body["attempt"])
            if held is None:
                raise ValueError("accepted stop has no open attempt")
            if (held.job, held.run_number) != (body["job"], body["run_number"]):
                raise ValueError("accepted stop disagrees with its open attempt")
            if held.stop is not None:
                raise ValueError("attempt already has an accepted first stop")
            self.attempts[held.attempt] = replace(held, stop=ORACLE_KILL, protects_stop=True)
        elif record.kind == "engine" and body.get("event") in _STOP_RECORDS:
            self._note_stops(body)
        elif record.kind == "dispatch_pending":
            if body.get("event") == "pending":
                self.pending[seq] = _pending(
                    seq, body["job"], body["run_number"], body["scheduled_at"]
                )
            else:
                self.pending.discard(int(body["pending"]))
        elif record.kind == "follow_up":
            self._note_follow_up(seq, body)
        elif record.kind == "config":
            self._note_config(seq, body)

    def omit_damaged_terminal_source(self, record: Record) -> None:
        """An offline diagnostic can still honor an admitted protection for this dispatch."""
        body = record.payload
        if record.kind != "outcome" and not (
            record.kind == "follow_up" and body.get("event") == "plan"
        ):
            return
        job, run, attempt = body.get("job"), body.get("run_number"), body.get("attempt")
        if not isinstance(job, str) or not is_wire_int(run) or not isinstance(attempt, str):
            return
        dispatch = self.dispatches.get(job)
        if dispatch is not None and (dispatch["run_number"], dispatch["attempt"]) == (run, attempt):
            self._omitted_terminal[attempt] = (job, run)

    def _check_input_work(self, seq: int, body: Mapping[str, Any]) -> None:
        self.check_terminal_payment()
        self._terminal_payment = None
        facts = tuple(ProtectedRun.model_validate(raw) for raw in body.get("protected_runs", ()))
        for fact in facts:
            if fact.phase == "terminal":
                plan = self.plans.get(fact.attempt)
                if plan is None:
                    identity = self._omitted_terminal.get(fact.attempt)
                    valid = identity is not None
                else:
                    identity = (plan.job, plan.run_number)
                    valid = plan.plan in ("complete", "hold")
                    valid &= fact.stop_cause == plan.stop_cause
                    before = fact.time_before_terminal
                    valid &= (
                        None if before is None else before.isoformat()
                    ) == plan.time_before_terminal
            else:
                attempt = self.attempts.get(fact.attempt)
                valid = attempt is not None and attempt.stop is not None
                identity = None if attempt is None else (attempt.job, attempt.run_number)
                if attempt is not None:
                    valid &= fact.stop_cause == (attempt.stop if attempt.protects_stop else None)
                    valid &= fact.time_before_terminal is None
            if not valid or identity != (fact.job, fact.run_number):
                raise StopProjectionError("protected run disagrees with its open attempt work")
        committed = {a.attempt for a in self.attempts.values() if a.protects_stop}
        committed.update(
            p.attempt
            for p in self.plans.values()
            if (p.stop_cause is not None or p.time_before_terminal is not None)
            and p.plan in ("complete", "hold")
        )
        if committed - {
            fact.attempt
            for fact in facts
            if fact.stop_cause is not None or fact.time_before_terminal is not None
        }:
            raise StopProjectionError(
                "input omits an accepted first stop or terminal ordering owner"
            )
        if (raw := body.get("clear_terminal")) is not None:
            terminal = OwedTerminal.model_validate(raw)
            plan = self.plans.get(terminal.attempt)
            if plan is None or plan.plan not in ("complete", "hold") or terminal != plan.terminal():
                raise ValueError("clear terminal step disagrees with its exact open plan")
            self._terminal_payment = (seq, terminal.attempt)
        if (payment := body.get("terminal_step")) is not None:
            terminal = OwedTerminal.model_validate(payment)
            plan = self.plans.get(terminal.attempt)
            if (
                plan is None
                or plan.stop_cause is None
                or plan.plan not in ("complete", "hold")
                or terminal != plan.terminal()
            ):
                raise StopProjectionError("terminal payment disagrees with its exact open plan")
            self._terminal_payment = (seq, terminal.attempt)
            self._required_payment = self._terminal_payment

    def _note_config(self, seq: int, body: Mapping[str, Any]) -> None:
        """An update's intent opens it and gives each attempt it stops the cause of its first
        stop, as the intent names it (`update_stop` unless the attempt took another first), to
        each one with no stop of its own yet; the application that names its token closes it."""
        if body.get("event") == "intent":
            self.update = {**body, "seq": seq}
            for entry in body.get("stop") or ():
                held = self.attempts.get(str(entry.get("attempt")))
                protects = entry.get("protects_stop", False)
                if protects and (
                    held is None
                    or held.stop is not None
                    or (held.job, held.run_number) != (entry["job"], entry["run_number"])
                ):
                    raise StopProjectionError("config first stop does not match the open attempt")
                if held is not None and held.stop is None:
                    cause = str(entry.get("cause") or UPDATE_STOP)
                    self.attempts[held.attempt] = replace(held, stop=cause, protects_stop=protects)
        elif self.update is not None and body.get("token") == self.update.get("token"):
            self.update = None

    def _note_stops(self, body: Mapping[str, Any]) -> None:
        """The stop each unsettled attempt was taking. The first stop an attempt took is its
        cause: the `draining` record fills only an attempt with none, its own `stops` naming the
        causes it already knew and `engine_stop` the rest; a shutdown record's `stops`, the
        engine's last word, replaces whatever is set (DL-426)."""
        stops = {str(a): c for a, c in dict(body.get("stops") or {}).items() if c is not None}
        draining = body.get("event") == "draining"
        if draining:
            unsettled = [str(a) for a in body.get("unsettled") or ()]
            stops = {a: stops.get(a, "engine_stop") for a in unsettled}
        for run_id, cause in stops.items():
            held = self.attempts.get(run_id)
            if held is not None and held.protects_stop and cause != held.stop:
                raise StopProjectionError("lifecycle stop changes the accepted first stop cause")
            if held is not None and (held.stop is None or not draining):
                self.attempts[run_id] = replace(held, stop=str(cause))

    def _note_follow_up(self, seq: int, body: Mapping[str, Any]) -> None:
        attempt = str(body["attempt"])
        if body.get("event") == "plan":
            if self.plans.get(attempt) is not None:
                raise ValueError("follow-up plan is already committed")
            owner = self._ended_owner
            expected = (
                owner.stop
                if owner is not None and owner.attempt == attempt and owner.protects_stop
                else None
            )
            if body.get("stop_cause") != expected:
                raise StopProjectionError("follow-up first stop disagrees with its attempt")
            if expected is not None and (
                owner is None or (owner.job, owner.run_number) != (body["job"], body["run_number"])
            ):
                raise StopProjectionError("follow-up first stop disagrees with its job or run")
            if body.get("steps"):
                self.plans[attempt] = _open_plan(seq, body, self._ended.get(attempt))
            self._ended_owner = None
            return
        plan = self.plans.get(attempt)
        if plan is not None and plan.stop_cause is not None and plan.plan in ("complete", "hold"):
            witnessed = (body.get("seq"), attempt)
            if witnessed != self._terminal_payment:
                raise StopProjectionError("terminal done mark lacks its authorized input receipt")
            self._required_payment = None
            self._terminal_payment = None
        self.plans.discard(attempt)


# ---------------------------------------------------------------- the position


#: The `engine` records that name the stops of the attempts the engine left unsettled.
_STOP_RECORDS: Final = frozenset({"draining", "clean_shutdown", "unclean_shutdown"})


def outcome_end(body: Mapping[str, Any]) -> str | None:
    """The end an `outcome` record holds, naive UTC ISO: the wrapper's recorded end, or for a
    completion with no wrapper end (an adapter's own result, or a wrapper's `ended_at` the
    spool decoder dropped, which the record's `dropped` names) the record's instant, the
    journal's time; None for an interruption with no wrapper end (DL-426, DL-582, spec-restart
    §4). A wrapper end that reaches a record has passed the decoder's check."""
    ended = (body.get("status") or {}).get("ended_at")
    if ended is not None:
        # a present end of any type is the wrapper's; one that does not read is refused, never
        # replaced by the record's instant (DL-585)
        if not isinstance(ended, str):
            raise ValueError(f"status.ended_at {ended!r} is not an ISO 8601 timestamp")
        return _utc(ended, "status.ended_at").isoformat()
    if body.get("outcome") in ("natural", "spawn_failed") and isinstance(body.get("at"), str):
        return _timestamp(body["at"], "at")
    return None


def _instant(value: object, field: str) -> datetime | None:
    """A record's or a snapshot's instant: None for no text, else the timestamp, or
    ValueError naming `field`."""
    return _parsed(value, field) if isinstance(value, str) else None


@dataclass
class Position:
    """The latest durable input, dispatch, drop or configuration instant (DL-493, DL-591)."""

    last_at: datetime | None = None

    def note(self, record: Record) -> None:
        """Fold a record (DL-584)."""
        staged = _PositionStage(self)
        staged.fold(record)
        staged.install()

    def to_payload(self) -> dict[str, Any]:
        return {"last_at": None if self.last_at is None else self.last_at.isoformat()}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> Position:
        if not isinstance(payload, Mapping) or payload.keys() != {"last_at"}:
            raise ValueError("position must contain only last_at")
        value = payload["last_at"]
        if value is None:
            return cls()
        if not isinstance(value, str):
            raise ValueError(f"position last_at {value!r} is not an ISO 8601 timestamp")
        stamp = _parsed(value, "position last_at")
        if stamp.tzinfo is not None:
            raise ValueError("position last_at must be a naive UTC timestamp")
        return cls(last_at=stamp)


class _PositionStage:
    """Stage the observed instant until its records commit (DL-584)."""

    def __init__(self, position: Position) -> None:
        self.position = position
        self.last_at = position.last_at

    def install(self) -> None:
        self.position.last_at = self.last_at

    def fold(self, record: Record) -> None:
        body = record.payload
        kind = record.kind
        stamp: datetime | None = None
        if kind == "config" and body.get("event") == "applied" or kind in {"input", "drop"}:
            stamp = _instant(body.get("at"), "at")
        elif kind == "dispatch":
            stamp = _instant(body.get("started_at"), "started_at")
        if stamp is not None and (self.last_at is None or stamp > self.last_at):
            self.last_at = stamp


# ---------------------------------------------------------------- the snapshot


def _canon_ready(value: object) -> Any:
    """ss3.2's two shape rules a pydantic dump does not apply: a set sorts by value and a tuple
    is a list. Datetimes stay datetimes; the encoder writes them."""
    if isinstance(value, Mapping):
        return {key: _canon_ready(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return [_canon_ready(item) for item in sorted(value)]
    if isinstance(value, (list, tuple)):
        return [_canon_ready(item) for item in value]
    return value


def oracle_rows(oracle: Oracle) -> dict[str, Any]:
    """The oracle's runtime state as the snapshot holds it: every row, the timers in `(due,
    token)` order, the three scalars no row holds, and what an update leaves behind it: the
    tombstones of removed jobs, the queue scan, the attempts and the global seeds owed to the
    next input, and the definitions of
    the ghost resources; and the last revision of each deleted global. `Oracle(catalog, carried=...)` installs it back (`restore_oracle`)."""
    store = oracle.store
    rows = CarriedRows(
        jobs=dict(store.job),
        globals_=dict(store.globals_),
        timers=tuple(store.timers()),
        timer_seq=store.timer_seq,
        schedule_seq=store.schedule_seq,
        schedule_floor=store.schedule_floor,
        consumed=dict(store.consumed),
        enqueue_counter=store.enqueue_counter,
        tombstones=dict(store.tombstones),
        global_tombstones=dict(store.global_tombstones),
        wake_owed=oracle._wake_owed,
        woken=dict(oracle._woken),
        edited_jobs=dict(oracle._edited_jobs),
        seeded=dict(oracle._seeded),
        ghosts=oracle.ghost_resources(),
        now=oracle._now,
    )
    # the owed attempts' key is written only while one is owed, so a snapshot owing none reads
    # on a build that does not know it (DL-564); the deleted globals' key and the owed seeds'
    # likewise (SEM-08, DL-579)
    empty = {
        key
        for key in ("woken", "edited_jobs", "seeded", "global_tombstones")
        if not getattr(rows, key)
    }
    dumped = _canon_ready(rows.model_dump(exclude=empty or None))
    assert isinstance(dumped, dict)
    return dumped


@dataclass(frozen=True)
class Snapshot:
    """What a snapshot restores (spec-wiring 1b): the oracle's rows, the log's position, the
    scheduler's position, the configuration rev, the open table and the update state."""

    seq: int
    rows: CarriedRows
    frontiers: Frontiers
    position: Position
    config_rev: int
    open: OpenTable
    update: Any = None
    #: the run history (`runner_history.run_history`): job -> the runs still open or ended
    #: inside the retention window, so a reader of a pruned store keeps their rows
    runs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: job -> the `Interrupted` evidence its hold carries until its next start (spec-crash)
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)


def encode_snapshot(
    oracle: Oracle,
    *,
    frontiers: Frontiers,
    position: Position,
    config_rev: int,
    open_table: OpenTable,
    runs: Mapping[str, list[dict[str, Any]]] | None = None,
    evidence: Mapping[str, Mapping[str, Any]] | None = None,
) -> bytes:
    """The snapshot's canonical bytes. The update state is the open table's update in STOPPING
    (its `config intent`), null when none stops. The writer reads them back before it stores
    them (`Engine.take_snapshot`, DL-585)."""
    return canonical_bytes(
        {
            "state_version": STATE_MACHINE_VERSION,
            "oracle": oracle_rows(oracle),
            "frontiers": {
                "committed_index": frontiers.committed_index,
                "applied_index": frontiers.applied_index,
                "at": None if frontiers.at is None else frontiers.at.isoformat(),
            },
            "position": position.to_payload(),
            "config_rev": config_rev,
            "open": open_table.to_payload(),
            "update": open_table.update,
            "runs": dict(runs or {}),
            "evidence": {job: dict(held) for job, held in (evidence or {}).items()},
        }
    )


def _with_update(table: OpenTable, update: Any) -> OpenTable:
    """`table` holding the snapshot's update in STOPPING: none, or its intent with its seq, read
    as the restart's resume reads it (`check_intent`). A value that is not an object is refused,
    never read as no update (DL-585)."""
    if update is None:
        table.update = None
        return table
    if not isinstance(update, Mapping):
        raise ValueError(f"update is {type(update).__name__}, not an object or null")
    try:
        check_restart_boxes(update)
    except EngineError as exc:
        raise ValueError(str(exc)) from exc
    seq = update.get("seq")
    if not is_wire_int(seq) or seq < 1:
        raise ValueError(f"update seq is {seq!r}, not an integer from 1")
    check_intent(update)
    table.update = dict(update)
    return table


def _with_revs(runs: dict[str, Any]) -> dict[str, Any]:
    """A snapshot's retained run history, every run with the configuration rev it opened under
    (`rev`, required: a reader never derives one), each read as the next snapshot's writer
    reads it (`runner_history.history_windows`), or ValueError."""
    from dsl41.runner_history import history_windows

    for job, kept in runs.items():
        for run in kept:
            if not is_wire_int(run.get("rev")):
                raise ValueError(f"retained run {job}.{run.get('run')} records no rev")
    history_windows(runs)
    return runs


def _held(evidence: object) -> dict[str, dict[str, Any]]:
    """A snapshot's held evidence: job -> the evidence its hold shows, with the run number it
    holds for, an integer from 1 (spec-crash), or ValueError naming the job (DL-585)."""
    if not isinstance(evidence, dict):
        raise ValueError(f"evidence is {type(evidence).__name__}, not an object")
    for job, held in evidence.items():
        run = held.get("run_number") if isinstance(held, dict) else None
        if not is_wire_int(run) or run < 1:
            raise ValueError(f"evidence[{job!r}] holds no run_number from 1: {held!r}")
        if held.get("kind") not in OUTCOMES:
            raise ValueError(f"evidence[{job!r}] holds no interruption kind: {held!r}")
    return {str(job): dict(held) for job, held in evidence.items()}


def check_root_ir_version(store: Store, *, where: str) -> None:
    """Refuse a store whose newest configuration is at an IR-F this build does not read, with
    DL-561's diagnosis and remedy: such a root belongs to the build that wrote it
    (protocol-evolution §3), so nothing else it holds is read. Any other fault of the row is
    left to its load."""
    with contextlib.suppress(KeyError, CanonError):
        payload = decode(store.get_config(store.current_config_rev()))
        catalog = payload.get("catalog") if isinstance(payload, dict) else None
        try:
            check_ir_version(catalog, where=where, remedy=IR_VERSION_REMEDY)
        except IRVersionError as exc:
            raise EngineError(str(exc)) from exc


def read_snapshot(store: Store, *, where: str) -> Snapshot | None:
    """The store's latest snapshot, or None. Every reader of a stored snapshot comes here, so
    the root's IR-F is checked before the snapshot is read (`check_root_ir_version`, DL-561); a
    snapshot another state version wrote is refused by name (DL-424)."""
    check_root_ir_version(store, where=where)
    try:
        stored = store.latest_snapshot()
    except CanonError as exc:  # text where the store keeps bytes
        raise StoredStateRefused(where, "snapshot", exc) from exc
    if stored is None:
        return None
    if stored.state_version != STATE_MACHINE_VERSION:
        raise EngineError(
            f"{where}: the snapshot at seq {stored.seq} has state version"
            f" {stored.state_version}, this build runs {STATE_MACHINE_VERSION} (DL-424)"
        )
    return decode_snapshot(stored.seq, stored.data, where=where)


def decode_snapshot(seq: int, data: bytes, *, where: str, remedy: str = STORED_REMEDY) -> Snapshot:
    """A stored snapshot read back; one that does not read, or whose rows break an invariant
    (`check_carried_rows`, the frontiers' indices, the open table's records, the held evidence,
    the retained runs) is refused naming `where`, its seq and the field, with `remedy`
    (DL-585)."""
    try:
        raw: Any = decode(data)
        if type(raw["state_version"]) is not int or raw["state_version"] != STATE_MACHINE_VERSION:
            raise ValueError("incompatible snapshot state_version")
        front = raw["frontiers"]
        for key in ("committed_index", "applied_index"):
            if not is_wire_int(front[key]) or front[key] < 0:
                raise ValueError(f"frontiers.{key} is {front[key]!r}, not an integer of at least 0")
        saved = raw["oracle"]
        check_carried_rows(saved)
        for key in ("schedule_seq", "schedule_floor"):
            if key not in saved:
                raise ValueError(f"missing v30 snapshot oracle.{key}")
        rows = CarriedRows.model_validate(saved)
        tokens = set()
        for name, row in rows.jobs.items():
            if (halt := row.schedule_halt) is not None and (
                halt.site.job != name
                or (rows.schedule_floor is None and halt.site.operation != "decision")
                or (
                    halt.site.occurrence is not None
                    and halt.site.occurrence.token > rows.schedule_seq
                )
            ):
                raise ValueError(f"invalid schedule halt for {name!r}")
            if row.schedule is None or (pending := row.schedule.pending) is None:
                continue
            if (
                rows.schedule_floor is None
                or pending.token in tokens
                or pending.token > rows.schedule_seq
                or row.status in LIVE_OR_QUEUED
            ):
                raise ValueError(f"invalid pending schedule occurrence for {name!r}")
            tokens.add(pending.token)
        opened = OpenTable.from_payload(raw["open"])
        RuntimeState.check_stop_eligibility(rows.jobs, opened.protected_runs())
        if any(d["seq"] > seq for d in opened.dispatches.values()):
            raise ValueError("snapshot dispatch lies beyond its sequence")
        if any(last > seq for last in opened.watch_changes.values()):
            raise ValueError("snapshot watch change lies beyond its sequence")
        return Snapshot(
            seq=seq,
            rows=rows,
            frontiers=Frontiers(
                committed_index=front["committed_index"],
                applied_index=front["applied_index"],
                at=_instant(front["at"], "frontiers.at"),
            ),
            position=Position.from_payload(raw["position"]),
            config_rev=_rev(raw["config_rev"]),
            open=_with_update(opened, raw.get("update")),
            update=raw.get("update"),
            runs=_with_revs(dict(raw["runs"])),
            evidence=_held(raw.get("evidence") or {}),
        )
    except CONTENT_FAULTS as exc:
        raise StoredStateRefused(where, f"snapshot at seq {seq}", exc, remedy=remedy) from exc


# ---------------------------------------------------------------- the writer


class FailureLatch:
    """Set synchronously when the engine fails, and never cleared (DL-563): a store write that
    raised, a live `StatechartError`, or an exception out of the engine loop. Memory may then
    hold what the store does not, so the exits that read memory say nothing more: the control
    server writes no line and the status hook's long-running check enqueues nothing. A
    cancellation and a clean stop do not set it.

    `cause` is the first failure, the one the loop raises. `gravest` is the most severe seen,
    the first cause and every later one: a `StatechartError` over a `TimeHalfStop` over any
    other; it decides the exit status. A later fault is handed to the reporter the engine binds,
    once per fault. The engine binds its stop to the first `set`, wherever it happened: a set
    latch and a running loop cannot coexist past the loop's next turn."""

    def __init__(self) -> None:
        self.cause: Exception | None = None
        self.gravest: Exception | None = None
        self._seen: list[Exception] = []
        self._on_set: Callable[[Exception], None] | None = None
        self._report: Callable[[Exception], None] | None = None

    @property
    def is_set(self) -> bool:
        return self.cause is not None

    def bind(
        self, on_set: Callable[[Exception], None], report: Callable[[Exception], None]
    ) -> None:
        """Call `on_set` with the cause at the first `set`, and `report` with each later fault.
        The latch is clear when the engine binds it: a store write that fails before the engine
        exists fails the start, which then builds no engine."""
        self._on_set, self._report = on_set, report

    def set(self, cause: Exception) -> None:
        if any(cause is seen for seen in self._seen):
            return
        self._seen.append(cause)
        if self.gravest is None or _gravity(cause) > _gravity(self.gravest):
            self.gravest = cause
        if self.cause is not None:
            if self._report is not None:
                self._report(cause)
            return
        self.cause = cause
        if self._on_set is not None:
            self._on_set(cause)


def _gravity(fault: Exception) -> int:
    """How severe a failure is for the exit status: a statechart error over a time-half stop
    over any other (DL-563)."""
    if isinstance(fault, StatechartError):
        return 2
    return 1 if isinstance(fault, TimeHalfStop) else 0


#: What a check of a record's content raises (DL-584): a refusal by name, and the errors the
#: folds and the readers raise on a value of the wrong shape (`CanonError` and pydantic's
#: `ValidationError` are `ValueError`s; `KeyError` and `IndexError` are `LookupError`s). Any
#: other exception, `MemoryError` or `OSError` among them, is not the record's fault and leaves
#: the append unchanged. A read of stored state tells the two apart the same way (DL-585): a
#: `sqlite3` error, an `OSError` or a `MemoryError` is the machine's, and keeps its code.
CONTENT_FAULTS: Final = (EngineError, ValueError, TypeError, LookupError, AttributeError)


class StoredStateRefused(EngineError):
    """Authoritative state read back from a store does not read, or breaks an invariant
    (DL-585): the text names `where` (the store file or the run root), what (a journal record
    and its seq, a snapshot and its seq), the step that refused it when there is one, and the
    fault, which names the field; then `remedy`, `STORED_REMEDY` unless the engine refuses its
    own snapshot's write. A start that meets it is refused before it activates anything, exit 2.
    The cause is chained."""

    def __init__(
        self,
        where: str,
        what: str,
        cause: Exception,
        *,
        step: str | None = None,
        remedy: str = STORED_REMEDY,
    ) -> None:
        super().__init__(f"{_unreadable(where, what, cause, step)}; {remedy}")


def _unreadable(where: str, what: str, cause: Exception, step: str | None = None) -> str:
    fault = str(cause) if isinstance(cause, EngineError) else f"{type(cause).__name__}: {cause}"
    failed = "" if step is None else f", at {step}"
    return f"{where}: unreadable {what}{failed}: {fault}"


class AppendRefused(EngineError):
    """A batch the journal refused before its commit (DL-584): one record's content failed a
    step of the prepare. Nothing was written, the store's sequence did not move, and the
    journal's open table, position and feeds are as they were. The text names the record, its
    place in the batch, the seq it would have taken and the step, then the fault; a refusal by
    name keeps its code. The cause is chained."""

    def __init__(
        self, record: Record, offset: int, count: int, seq: int, step: str, cause: Exception
    ) -> None:
        fault = str(cause) if isinstance(cause, EngineError) else f"{type(cause).__name__}: {cause}"
        super().__init__(
            f"append refused, nothing written: record {offset + 1} of {count}"
            f" ({record.kind}, for seq {seq}) failed {step}: {fault}",
            code=cause.code if isinstance(cause, EngineError) else None,
        )
        self.seq = seq
        self.step = step


@dataclass
class _Prepared:
    """One batch's prepare: the staged open table and position, each wire record with the
    bytes of its stream line, and the history index's record rows, in seq order (DL-584)."""

    open: _OpenStage
    position: _PositionStage
    wires: list[tuple[dict[str, Any], int]] = field(default_factory=list)
    owners: list[RecordOwner] = field(default_factory=list)
    #: each input's request id by its index, for the decision after it (`_check_replay`)
    inputs: dict[Any, Any] = field(default_factory=dict)
    #: the run each STATUS input named, by its index, for its decision (`record_owner`)
    status: dict[Any, tuple[str, int | None]] = field(default_factory=dict)

    def take(self, seq: int, offset: int, record: Record) -> tuple[str, Exception] | None:
        """Run the prepare's steps on `record` at `seq`, over what the records taken before it
        left: its check, the open table's fold, the position's fold, its wire projection and
        that line's encoded size, the readers of the replay and the restart (`_check_replay`),
        and its history index row. Answers the first step whose content fault
        (`CONTENT_FAULTS`) refused it, with the fault, or None; any other exception leaves as
        it is (DL-584). The append and the read of a store's tail share it (DL-585)."""
        step = "its check"
        try:
            check_record(record)
            step = "the open table's fold"
            self.open.fold(seq, record)
            step = "the position's fold"
            self.position.fold(record)
            step = "its wire projection"
            wire = _project(record)
            if wire is not None:
                step = "its encoded size"
                self.wires.append((wire, _wire_size(wire)))
            step = "the readers of the replay and the restart"
            _check_replay(record, wire, self.inputs)
            step = "its history index row"
            owner = record_owner(offset, record, self.status)
        except CONTENT_FAULTS as exc:
            return step, exc
        if owner is not None:
            self.owners.append(owner)
        return None


@dataclass(frozen=True)
class Tail:
    """A store's records after a snapshot's seq (or all of them), each read as the append that
    wrote them prepared it (`read_tail`): the records in seq order, the wire records among
    them in order, and the open table and the position they leave."""

    records: list[tuple[int, Record]]
    wires: list[dict[str, Any]]
    open: OpenTable
    position: Position


@dataclass(frozen=True)
class OfflineRead:
    """What an offline reader read of a store's records: the wire records, and each record it
    left out because it does not read, by seq, as one line naming the record, the step and the
    field (DL-585)."""

    wires: list[dict[str, Any]]
    damaged: list[tuple[int, str]]


def _replayed(record: Record) -> bool:
    """Whether a replay reads the record's state changes."""
    body = record.payload
    stop = body.get("stop")
    return (
        record.kind in ("input", "decision")
        or (
            record.kind == "config"
            and (
                body.get("event") == "applied"
                or (
                    isinstance(stop, list)
                    and any(isinstance(item, dict) and "protects_stop" in item for item in stop)
                )
            )
        )
        or (record.kind == "follow_up" and ("stop_cause" in body or "time_before_terminal" in body))
    )


def check_seeded(body: Mapping[str, Any], configuration: Configuration) -> None:
    """The globals a `config applied` record seeds are ones its revision declares (DL-579), or
    ValueError naming the name and the rev (DL-585)."""
    declared = configuration.catalog.globals_declared
    for name in body.get("seeded") or ():
        if name not in declared:
            raise ValueError(
                f"seeded {name!r} is no global configuration rev {body['rev']} declares"
            )


def read_offline(
    store: Store,
    after: int,
    *,
    where: str,
    configs: Configurations | None = None,
    open_table: OpenTable | None = None,
) -> OfflineRead:
    """The records after `after` for a replay that starts nothing (`dsl41 journal`, `dsl41
    runs`), each read through the prepare's steps as a restart reads its tail
    (`_Prepared.take`), over empty tables. A row that does not decode, and an input, a decision
    or a configuration's application that does not read, refuse the read by name
    (`StoredStateRefused`): the replay cannot do without them. With `configs`, each
    application's seeded names are checked against its revision (`check_seeded`). Any other
    record that does not read is left out and named, and the read goes on (DL-585)."""
    opened = _tail_open_table(after, open_table, where=where)
    prepared = _Prepared(_OpenStage(opened), _PositionStage(Position()))
    damaged: list[tuple[int, str]] = []
    try:
        for offset, (seq, record) in enumerate(store.read_from(after)):
            kept = len(prepared.wires)
            failed = prepared.take(seq, offset, record)
            if failed is None and configs is not None and record.kind == "config":
                body = record.payload
                if body.get("event") == "applied":
                    try:
                        check_seeded(body, configs(int(body["rev"])))
                    except ValueError as fault:
                        failed = ("its revision's globals", fault)
            if failed is None:
                continue
            step, cause = failed
            what = f"journal record at seq {seq} ({record.kind})"
            if _replayed(record) or isinstance(cause, StopProjectionError):
                raise StoredStateRefused(where, what, cause, step=step) from cause
            del prepared.wires[kept:]
            prepared.open.omit_damaged_terminal_source(record)
            damaged.append((seq, f"{_unreadable(where, what, cause, step)}; left out"))
        prepared.open.check_terminal_payment()
    except StopProjectionError as exc:
        raise StoredStateRefused(where, "terminal payment", exc) from exc
    except UnreadableRecord as exc:
        raise StoredStateRefused(where, f"journal record at seq {exc.seq}", exc) from exc
    return OfflineRead([wire for wire, _ in prepared.wires], damaged)


def wire_records(store: Store, *, where: str, skip: Collection[int] = ()) -> OfflineRead:
    """Every retained record's wire projection (`wire_record`), for `dsl41 runs`'s history: a
    pruned head is read as it is, so only each record's own check runs. A row that does not
    decode, and a record a replay reads whose check refuses it, refuse the read by name; any
    other is left out and named. The records in `skip`, which another read left out, are left
    out here too, so they contribute nothing (DL-585)."""
    wires: list[dict[str, Any]] = []
    damaged: list[tuple[int, str]] = []
    try:
        for seq, record in store.read_from(0):
            if seq in skip:
                continue
            try:
                wire = wire_record(record)
            except CONTENT_FAULTS as exc:
                what = f"journal record at seq {seq} ({record.kind})"
                if _replayed(record):
                    raise StoredStateRefused(where, what, exc, step="its check") from exc
                damaged.append((seq, f"{_unreadable(where, what, exc, 'its check')}; left out"))
                continue
            if wire is not None:
                wires.append(wire)
    except UnreadableRecord as exc:
        raise StoredStateRefused(where, f"journal record at seq {exc.seq}", exc) from exc
    return OfflineRead(wires, damaged)


def read_tail(
    store: Store,
    after: int,
    *,
    where: str,
    open_table: OpenTable | None = None,
    position: Position | None = None,
) -> Tail:
    """Read the records after `after` through the steps of the append's prepare
    (`_Prepared.take`), each over what those before it left, and fold them into `open_table`
    and `position` (a snapshot's; empty ones when not given) once every record has passed. A
    record that does not decode or fails a step is refused with `StoredStateRefused`, naming
    `where`, its seq, its kind and the step, and the table and the position are left as they
    were. Any other exception (the store's I/O) leaves as it is. The restart and the offline
    replay read a tail here (DL-584, DL-585)."""
    open_table = _tail_open_table(after, open_table, where=where)
    position = Position() if position is None else position
    prepared = _Prepared(_OpenStage(open_table), _PositionStage(position))
    records: list[tuple[int, Record]] = []
    try:
        for offset, (seq, record) in enumerate(store.read_from(after)):
            failed = prepared.take(seq, offset, record)
            if failed is not None:
                step, exc = failed
                what = f"journal record at seq {seq} ({record.kind})"
                raise StoredStateRefused(where, what, exc, step=step) from exc
            records.append((seq, record))
        prepared.open.check_terminal_payment()
    except StopProjectionError as exc:
        raise StoredStateRefused(where, "terminal payment", exc) from exc
    except UnreadableRecord as exc:
        raise StoredStateRefused(where, f"journal record at seq {exc.seq}", exc) from exc
    prepared.open.install()
    prepared.position.install()
    return Tail(records, [wire for wire, _ in prepared.wires], open_table, position)


def _tail_open_table(after: int, opened: OpenTable | None, *, where: str) -> OpenTable:
    if after and opened is None:
        raise EngineError(f"{where}: a journal suffix requires its snapshot's open table")
    return OpenTable() if opened is None else opened


class Journal:
    """The one writer over an engine's store (module docstring).

    Every append re-proves the run root's lock first (S6b), when there is one: an engine that
    cannot prove it holds the root appends nothing, and a `dispatch` record precedes every
    start, so fencing appends fences dispatch. An append is prepared, committed, then installed
    (DL-584): everything that can fail on the records' content runs before the commit, and
    after it the prepared changes go into the open table and the position, and the records the
    wire carries are fanned out to the live subscribe feeds (DL-267). `last_seq` is the seq of
    the newest record this writer saw committed: the subscribe seam."""

    def __init__(
        self,
        store: Store,
        *,
        lock: Proof | None = None,
        path: Path | None = None,
        open_table: OpenTable | None = None,
        position: Position | None = None,
        writable: bool = True,
    ) -> None:
        self.store = store
        #: the store file, None for a `MemoryStore`
        self.path = path
        meta = store.meta()
        #: concurrency-model ss2: this store's identity, part of every fingerprint
        self.baseline_id = meta.get("baseline_id", "")
        self.clock_domain = meta.get("clock_domain", "virtual")
        #: the run root's identity, the first half of every process cookie (spec-restart §3);
        #: None for a store written before it, which a restart refuses
        self.root_id = meta.get("root_id")
        self._lock = lock
        self._subscribers: list[Subscription] = []
        #: whether this start may append: False from an engine start's opening until it has
        #: passed every refusal and committed its history row, and `append` refuses then, so
        #: nothing is recorded, not even `shutdown_during_startup` (DL-553)
        self.writable = writable
        self.open = open_table if open_table is not None else OpenTable()
        self.position = position if position is not None else Position()
        self.last_seq = store.last_seq()
        #: why `transitions` declines for this run: the start could not settle its rows
        #: (`runner_transitions.begin`, DL-536); None when it serves
        self.transitions_declined: str | None = None
        #: the history this start began in the transition rows, once every start step
        #: succeeded; `status` names it (DL-541). None after a failed tidying step (DL-553)
        self.history: str | None = None
        #: why the history index serves no read for this run: the start could not settle its
        #: rows (`runner_transitions.settle_history`, DL-539); None when it serves
        self.history_declined: str | None = None
        #: set where a write to the store raises (`writing`); the engine shares it (DL-563)
        self.failure = FailureLatch()

    @contextlib.contextmanager
    def writing(self) -> Iterator[None]:
        """One write to the store, or a step that ends in one: an exception out of it sets
        `failure` before it leaves, so no reader of memory answers past it (DL-563)."""
        try:
            yield
        except Exception as exc:
            self.failure.set(exc)
            raise

    def prove(self) -> None:
        """Re-prove the run root's lock (S6b), when there is one. The engine asks before it
        applies an input, so an engine that lost the root changes nothing, not even in memory."""
        if self._lock is not None:
            self._lock.check()

    def append(
        self,
        *records: Record,
        transitions: Sequence[TraceEntry] = (),
        rev: int | None = None,
        produced_by: int = 0,
        config: ConfigRow | None = None,
        stop_oracle: Oracle | None = None,
    ) -> int:
        """Append `records` in one transaction; answer the last seq. `transitions` are the
        trace entries the record at offset `produced_by` produced, the first by default,
        committed with it (DL-536). The history index's rows commit with them too, a run's
        opening under `rev`, the configuration rev in force (`index_rows`, DL-539). `config`
        is the next configuration row, committed in the same transaction (DL-560). A journal
        not yet `writable` refuses before anything is written (DL-553). Any other exception
        out of it sets `failure` (DL-563).

        Three parts, in this order (DL-584). The prepare (`_prepare`) runs every step that can
        fail on the records' content, and a batch whose content fails one is refused with
        `AppendRefused` before anything is written. The commit is the store's one transaction.
        The install assigns what the prepare computed and publishes; nothing in it reads a
        record's content again, so only a subscriber's statechart error can raise out of it."""
        if not self.writable:
            raise StoreError(
                "the journal takes no record before this start has passed every refusal and"
                " committed its history row (DL-553)"
            )
        with self.writing():
            prepared = self._prepare(records)
            openings = run_openings(transitions, rev)
            self.prove()
            if stop_oracle is not None:
                affected = tuple(
                    fact
                    for wire, _size in prepared.wires
                    if wire["rec"] == "job_stop"
                    for fact in _read_stop_projection(wire)[0]
                )
                if affected:
                    _project_stop_owners(
                        stop_oracle,
                        _protected_runs(
                            prepared.open.attempts.values(), prepared.open.plans.values()
                        ),
                        affected,
                    )
                prepared.open.check_stop_eligibility(stop_oracle)
            last = self.store.append(
                *records,
                transitions=[entry.model_dump() for entry in transitions],
                openings=openings,
                owners=prepared.owners,
                produced_by=produced_by,
                config=config,
            )
            prepared.open.install()
            prepared.position.install()
            self.last_seq = last
            for wire, size in prepared.wires:
                self._publish(wire, size)
            return last

    def _prepare(self, records: Sequence[Record]) -> _Prepared:
        """The prepare of one batch: each record in order, over the staged effect of those
        before it, through its check, the open table's fold, the position's fold, its wire
        projection and that line's encoded size, the readers of the replay and the restart
        (`_check_replay`), and its history index row. The journal's own state is untouched. The
        first content fault (`CONTENT_FAULTS`) refuses the batch, naming the record and the
        step; any other exception leaves as it is (DL-584)."""
        prepared = _Prepared(_OpenStage(self.open), _PositionStage(self.position))
        first = self.next_seq()
        for offset, record in enumerate(records):
            failed = prepared.take(first + offset, offset, record)
            if failed is not None:
                step, exc = failed
                raise AppendRefused(
                    record, offset, len(records), first + offset, step, exc
                ) from exc
        prepared.open.check_terminal_payment()
        return prepared

    def next_seq(self) -> int:
        """The seq the next appended record takes. One writer holds the store, so a done mark
        can name the seq of the effect record appended before it in one transaction."""
        return self.store.last_seq() + 1

    # ---- the records

    def admission(
        self,
        attempt: Attempt,
        result: ApplyResult,
        *also: Record,
        transitions: Sequence[TraceEntry] = (),
        rev: int | None = None,
        stop_oracle: Oracle | None = None,
    ) -> int:
        """One admission (concurrency-model ss4 steps 4-7) as one transaction: the attempt, its
        decision, the records the caller appends with them (a plan step's done mark), and the
        trace entries the apply produced, under the input record's seq (DL-536), with the
        history index's rows under `rev` (DL-539). A native rejection names one of the
        append-only `STORED_CODES` (period-model ss2.3)."""
        if result.decision == "rejected" and result.code not in STORED_CODES:
            raise EngineError(
                f"decision {result.index}: a native rejection names its stored code"
                f" at birth, and this one names {result.code!r}"
            )
        return self.append(
            input_record(attempt),
            decision_record(attempt, result),
            *also,
            transitions=transitions,
            rev=rev,
            stop_oracle=stop_oracle,
        )

    def drop(self, ev: Event, reason: str) -> None:
        """A scheduler tick missed across downtime (E9), recorded once."""
        at = ev.at.isoformat()
        self.append(
            Record(
                ev.at,
                "drop",
                ev.source,
                None,
                {"at": at, "kind": ev.kind, "payload": dict(ev.payload), "reason": reason},
            )
        )

    def preflight(self, items: list[PreflightItem], at: datetime) -> None:
        """ss8: WARN prints, records, and runs; the record keeps the stated caveats next to the
        inputs. Replay ignores it."""
        self.append(
            Record(at, "preflight", None, None, {"items": [item.model_dump() for item in items]})
        )

    def engine(self, event: str, when: datetime, **fields: Any) -> int:
        """One `engine` lifecycle record, stamped `when`."""
        body = {"event": event, "at": when.isoformat(), **fields}
        return self.append(Record(when, "engine", None, None, body))

    # ---- subscribe fan-out

    def subscribe(
        self,
        machines: Executor,
        on_overflow: Callable[[str], None] | None = None,
        *,
        budget: int = sys.maxsize,
    ) -> Subscription:
        """A live feed of every wire record appended from now on, held to `budget` bytes (the
        control server passes ss5's). `machines` is the engine's executor, which runs the feed's
        `SUBSCRIPTION` instance. `on_overflow` is called once, synchronously inside the append
        that overflowed the feed, after the feed is removed and every other feed has the record
        (control-protocol ss5, DL-267)."""
        feed = Subscription(machines, budget, on_overflow)
        self._subscribers.append(feed)
        return feed

    def unsubscribe(self, feed: Subscription) -> None:
        """The feed's stream ended. A feed removed on overflow is not in the fan-out, posts
        nothing, and stays `removed`."""
        if feed in self._subscribers:
            self._subscribers.remove(feed)
            feed.close()

    def _publish(self, record: dict[str, Any], size: int) -> None:
        """Fan one durable record out to the live feeds. A feed it does not fit is removed, never
        grown and never left open with a hole in it (control-protocol ss5, DL-267); the removal
        is carried out once every feed has been offered the record."""
        overflowed = [feed for feed in self._subscribers if not feed.offer(record, size)]
        for feed in overflowed:
            self._subscribers.remove(feed)
        for feed in overflowed:  # only once every feed has the record
            feed.tell_owner()

    def close(self) -> None:
        """Close the store and release the lock: for an engine the two end together (S6a)."""
        self.detach()
        if self._lock is not None:
            self._lock.release()

    def detach(self) -> None:
        """Close the store, leaving the lock where it is."""
        self.store.close()


def input_record(attempt: Attempt) -> Record:
    """The `input` record of one admitted attempt. `expect` and `claimed_actor` ride only where
    they exist: an input the engine raised has neither (ss7)."""
    body: dict[str, Any] = {
        "index": attempt.index,
        "at": attempt.at.isoformat(),
        "request_id": attempt.request_id,
        "fingerprint": attempt.fingerprint,
    }
    if attempt.kind is not None:
        body |= {"kind": attempt.kind, "payload": attempt.payload, "source": attempt.source}
    if attempt.schedule is not None:
        body["schedule"] = attempt.schedule.model_dump(mode="json")
        body["source"] = attempt.source
    if attempt.protected_runs:
        body["protected_runs"] = [fact.model_dump(mode="json") for fact in attempt.protected_runs]
    if attempt.clear_terminal is not None:
        body["clear_terminal"] = attempt.clear_terminal.model_dump(mode="json")
    if attempt.terminal_step is not None:
        body["terminal_step"] = attempt.terminal_step.model_dump(mode="json")
    if attempt.expect is not None:
        body["expect"] = attempt.expect
    if attempt.claimed_actor is not None:
        body["claimed_actor"] = attempt.claimed_actor
    return Record(attempt.at, "input", attempt.source, None, body)


def decision_record(attempt: Attempt, result: ApplyResult) -> Record:
    """The `decision` record of one attempt, keyed by its request id."""
    return Record(
        attempt.at,
        "decision",
        attempt.source,
        result.request_id,
        {
            "index": result.index,
            "request_id": result.request_id,
            "fingerprint": attempt.fingerprint,
            "decision": result.decision,
            "reason": result.reason,
            "code": result.code,
            "revisions": result.revisions,
            **(
                {"stop_noop": result.stop_noop.model_dump(mode="json")}
                if result.stop_noop is not None
                else {}
            ),
            **(
                {"schedule_release": result.schedule_release.model_dump(mode="json")}
                if result.schedule_release is not None
                else {}
            ),
            **fault_payload(result.schedule_faults),
            **(
                {
                    "schedule_settlements": [
                        item.model_dump(mode="json") for item in result.schedule_settlements
                    ]
                }
                if result.schedule_settlements
                else {}
            ),
        },
    )


def dispatch_record(
    job: str,
    run_number: int,
    *,
    attempt: str,
    spool: str | None,
    started_at: datetime,
    rev: int,
    ordinal: int = 1,
    env: Mapping[str, str] | None = None,
    discharges: int | None = None,
    after: str | None = None,
    first_dispatch_seq: int | None = None,
    inherited: Mapping[str, str] | None = None,
    paths: Mapping[str, str | None] | None = None,
    cwd: str | None = None,
) -> Record:
    """One attempt's launch intent (DL-118, DL-425). An `attempt` outside the ss11a grammar is
    refused, as a freehand id would split the one key. `attempt` is the run id, the attempt's
    durable identity; `ordinal` names its spool directory and its display. `rev` is the
    configuration rev it is dispatched under, the attempt's own (DL-427). `after` is the cause of
    the stop a replacement follows, or `exit N` for a retry (DL-426, DL-485)."""
    if not is_valid_run_id(attempt):
        raise EngineError(
            f"dispatch {job}.{run_number}: run_id {attempt!r} is outside the ss11a uuid4"
            " grammar (DL-118)"
        )
    body: dict[str, Any] = {
        "job": job,
        "run_number": run_number,
        "attempt": attempt,
        "ordinal": ordinal,
        "spool": spool,
        "env": dict(env or {}),
        "started_at": started_at.isoformat(),
        "rev": rev,
    }
    if first_dispatch_seq is not None:
        body.update(
            first_dispatch_seq=first_dispatch_seq,
            inherited=dict(inherited or {}),
            paths=dict(paths or {}),
            cwd=cwd,
        )
    if discharges is not None:
        body["discharges"] = discharges
    if after is not None:
        body["after"] = after
    return Record(started_at, "dispatch", None, None, body)


def pending_record(job: str, run_number: int, scheduled_at: datetime, at: datetime) -> Record:
    """A start decision the engine owes and has not dispatched (`dispatch_pending`): the run it
    starts and the instant its invocation names."""
    return Record(
        at,
        "dispatch_pending",
        None,
        None,
        {
            "event": "pending",
            "job": job,
            "run_number": run_number,
            "scheduled_at": scheduled_at.isoformat(),
        },
    )


def discharged_record(pending: int, at: datetime) -> Record:
    """The close of the `dispatch_pending` record at seq `pending` with no launch: its run is no
    longer wanted (DL-232, DL-551)."""
    return Record(
        at,
        "dispatch_pending",
        None,
        None,
        {"event": "discharged", "pending": pending, "dispatch": None},
    )


def follow_up_done(attempt: str, step: int, seq: int | None, at: datetime) -> Record:
    """One plan step's done mark: `seq` is the record that discharged it, None for a step whose
    effect the run does not need (the oracle moved past the run first)."""
    return Record(
        at, "follow_up", None, None, {"event": "done", "attempt": attempt, "step": step, "seq": seq}
    )


def index_rows(
    records: Sequence[Record], transitions: Sequence[TraceEntry], rev: int | None
) -> tuple[list[RunOpening], list[RecordOwner]]:
    """The history index's rows of one append (DL-539), from its records alone.

    Each status entry (a transition `old->new`) that carries a run number opens that run under
    `rev`, keyed as its `transitions` row; START_REFUSED carries the current run's number and
    opens none. A `dispatch` and an `outcome` belong to the run they name: the writer of
    an outcome copies the job and run number of the attempt it ends, as its dispatch holds them.
    A STATUS `input` belongs to its payload's job and run number, or to no named run when it
    names none (an operator's CHANGE_STATUS), and its `decision`, which names only the admission
    index, to the same; one with no string job, and its decision, belong to no job and have no
    row. No other record is indexed. A numbered entry with no `rev` is refused,
    before anything is written."""
    owners: list[RecordOwner] = []
    status: dict[Any, tuple[str, int | None]] = {}
    openings = run_openings(transitions, rev)
    for offset, record in enumerate(records):
        owner = record_owner(offset, record, status)
        if owner is not None:
            owners.append(owner)
    return openings, owners


def run_openings(transitions: Sequence[TraceEntry], rev: int | None) -> list[RunOpening]:
    """The `job_runs` rows of one append's trace entries (`index_rows`)."""
    openings: list[RunOpening] = []
    for n, entry in enumerate(transitions):
        if entry.run_number is None or "->" not in entry.transition:
            continue
        if rev is None:
            raise EngineError(
                f"{entry.job}.{entry.run_number}: a run's opening commits with the"
                " configuration rev in force (DL-539)"
            )
        openings.append(RunOpening(n, entry.job, entry.run_number, rev))
    return openings


def record_owner(
    offset: int, record: Record, status: dict[Any, tuple[str, int | None]]
) -> RecordOwner | None:
    """The `job_records` row of the record at `offset` of one append (`index_rows`), or None.
    `status` holds the run each STATUS input of the append named, by its index, for its
    decision."""
    body = record.payload
    if record.kind in ("dispatch", "outcome"):
        owner = _job_run(body.get("job"), body.get("run_number"))
    elif record.kind == "input" and body.get("kind") == "STATUS":
        payload = body.get("payload") or {}
        owner = _job_run(payload.get("job"), payload.get("run_number"))
        if owner is not None:
            status[body.get("index")] = owner
    elif record.kind == "decision":
        owner = status.get(body.get("index"))
    else:
        return None
    return None if owner is None else RecordOwner(offset, *owner)


def _job_run(job: object, run_number: object) -> tuple[str, int | None] | None:
    """A record's job and run number as the index holds them (DL-539). A record with no string
    job belongs to no job's history: None. A run number names a run as the run-history fold
    reads it (`runner_history`: an `int` instance, so a bool is its integer value), and only
    from `RUN_NUMBER_MIN` up to `RUN_NUMBER_END`, the store's signed 64-bit integers, so an
    index row never fails a commit its records would pass; any other value names no run. The
    number is made a plain `int` before it is compared, so a subclass (an `IntEnum`) compares
    as its value."""
    if not isinstance(job, str):
        return None
    if (
        isinstance(run_number, int)
        and RUN_NUMBER_MIN <= (value := int(run_number)) < RUN_NUMBER_END
    ):
        return job, value
    return job, None


# ---------------------------------------------------------------- readers


def store_path(path: Path | str) -> Path:
    """The store file a reader names: a run root or its `engine.db`."""
    path = Path(path)
    return path if path.name == STORE_NAME else path / STORE_NAME


def open_reader(path: Path | str) -> SqliteStore:
    """A read-only connection to a run root's store. A root with no store is refused, and so is
    a 1.x root, by name: 2.0.0 reads `engine.db` only."""
    file = store_path(path)
    if not file.exists():
        root = file.parent
        if (root / "journal.jsonl").exists() or (root / "wal").is_dir():
            raise EngineError(
                f"{root}: a 1.x run root (journal.jsonl or wal/): 2.0.0 reads {STORE_NAME}"
                " only, and a 1.x root cannot be resumed or read"
            )
        raise EngineError(f"{root}: no {STORE_NAME} here: not a run root")
    try:
        return SqliteStore(file, read_only=True)
    except (StoreError, OSError) as exc:
        raise EngineError(f"{file}: {exc}") from exc
    except Exception as exc:  # sqlite3.Error is not an OSError
        raise EngineError(f"{file}: {exc}") from exc


def read_records(path: Path | str, after: int = 0) -> list[tuple[int, Record]]:
    """Every record of a run root's store after `after`, in seq order."""
    store = open_reader(path)
    try:
        return list(store.read_from(after))
    finally:
        store.close()


def schedule_settlements(store: Store, *, job: str | None = None) -> list[dict[str, Any]]:
    """The schedule accounting in the retained decisions and configuration swaps (DL-591)."""
    return [
        entry
        for _, record in store.read_from(0)
        if record.kind in {"decision", "config"}
        for entry in record.payload.get("schedule_settlements", ())
        if job is None or entry["job"] == job
    ]


def read_journal(path: Path | Store) -> list[dict[str, Any]]:
    """The wire projection of every retained record (`wire_record`), in seq order: what a
    subscriber with `since: 0` receives. `path` is a run root, its store file, or a store."""
    if isinstance(path, (str, Path)):
        records: Iterable[tuple[int, Record]] = read_records(path)
    else:
        records = list(path.read_from(0))
    return [wire for _, record in records if (wire := wire_record(record)) is not None]


@dataclass(frozen=True)
class Backfill:
    """What one resuming subscriber is owed (DL-135): the lowest index this store can still
    serve when the cursor is below it, and every retained wire record after the cursor."""

    gap_from: int | None
    records: list[dict[str, Any]]


class BackfillRefused(EngineError):
    """A refusal on the backfill read; the control code is `backfill_refused` (control-protocol
    ss2)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="backfill_refused")


def read_backfill(store: Store, *, since: int, upto: int) -> Backfill:
    """The wire records a subscriber resuming at `since` is owed, up to the store seq `upto` (the
    seam the caller captured as it joined the fan-out). The cut is positional: everything after
    the last input whose index is at or below `since`.

    A cursor below the earliest index the store can serve gets the gap marker
    (control-protocol ss5): `earliest_retained` is the first retained input's index, and the gap
    holds when `max(since, 0) < earliest - 1`. A pruned store that retains no input yet serves
    from the index after the last one its latest snapshot covers, so a subscriber hears of the
    pruned inputs even then."""
    try:
        everything = list(store.read_from(0))
        retained = [(seq, record) for seq, record in everything if seq <= upto]
        wires = [(record, wire_record(record)) for _, record in retained]
        earliest = next(
            (int(record.payload["index"]) for _, record in everything if record.kind == "input"),
            None,
        )
        pruned = bool(everything) and everything[0][0] > 1
        if pruned and earliest is None:
            earliest = _index_after_snapshot(store)
    except (StoreError, CanonError, EngineError) as exc:
        raise BackfillRefused(f"the store cannot be read: {exc}") from exc
    gap = pruned and earliest is not None and max(since, 0) < earliest - 1
    cut = 0
    for position, (record, _) in enumerate(wires):
        if record.kind == "input" and int(record.payload["index"]) <= since:
            cut = position + 1
    return Backfill(
        gap_from=earliest if gap else None,
        records=[wire for _, wire in wires[cut:] if wire is not None],
    )


def _index_after_snapshot(store: Store) -> int:
    """The index the next input takes, read from the latest snapshot: on a pruned store with no
    input retained, every input is at or below the snapshot's committed index. A store pruned
    with no snapshot breaks the pruner's rule and is refused."""
    snapshot = read_snapshot(store, where="the backfill")
    if snapshot is None:
        raise EngineError("the store's head is pruned and it holds no snapshot")
    return snapshot.frontiers.committed_index + 1


# ---------------------------------------------------------------- replay


def read_attempts(records: list[dict[str, Any]]) -> list[Attempt]:
    """The admitted inputs of a wire projection, in admission order."""
    attempts = [a for record in records if (a := _attempt_of(record)) is not None]
    return sorted(attempts, key=lambda a: a.index)


def _attempt_of(record: Mapping[str, Any]) -> Attempt | None:
    """The attempt one wire record admitted, or None for a record that is not an attempt."""
    rec = record.get("rec")
    if rec not in ("input", "advance"):
        return None
    return Attempt(
        index=int(record["seq"]),
        at=datetime.fromisoformat(record["at"]),
        request_id=str(record["request_id"]),
        fingerprint=str(record["fingerprint"]),
        kind=record.get("kind") if rec == "input" else None,
        payload=dict(record.get("payload") or {}),
        source=record.get("source"),
        expect=record.get("expect"),
        claimed_actor=record.get("claimed_actor"),
        schedule=record.get("schedule"),
        protected_runs=record.get("protected_runs") or (),
        clear_terminal=record.get("clear_terminal"),
        terminal_step=record.get("terminal_step"),
    )


def _result_of(record: Mapping[str, Any]) -> ApplyResult:
    return ApplyResult(
        index=int(record["index"]),
        request_id=str(record["request_id"]),
        decision=record["decision"],
        reason=record.get("reason"),
        code=record.get("code"),
        revisions=record.get("revisions") or {},
        schedule_settlements=record.get("schedule_settlements") or (),
        schedule_faults=read_faults(record),
        schedule_release=record.get("schedule_release"),
        stop_noop=record.get("stop_noop"),
    )


def read_decisions(
    records: list[dict[str, Any]], machines: Executor | None = None
) -> DecisionIndex:
    """The durable decisions, indexed, in store order: an attempt opens its request id's
    `ADMISSION` instance and its decision closes it. `machines` is the executor the index runs
    on: an engine's, or the index's own.

    A `StatechartError` stops the read as itself, its report naming the input (statechart-engine
    ss5)."""
    index = DecisionIndex(machines)
    for record in records:
        attempt = _attempt_of(record)
        if attempt is not None:
            try:
                index.note(attempt)
            except StatechartError as exc:
                raise _at_input(exc, attempt)
        elif record.get("rec") == "decision":
            result = _result_of(record)
            try:
                index.record(result)
            except StatechartError as exc:
                exc.facts.append(("input", f"{result.index}: the {result.decision} decision"))
                raise
    return index


def dispatched_runs(records: list[dict[str, Any]]) -> dict[tuple[str, int], str]:
    """`(job, run_number) -> run_id` of each run's latest dispatched attempt (DL-118): the
    identity that run's spool evidence must name. A `run_id` outside the ss11a grammar is
    refused: the reader keeps the key whole as the writer does."""
    runs: dict[tuple[str, int], str] = {}
    for record in records:
        if record.get("rec") != "dispatch":
            continue
        job, run_number, run_id = str(record["job"]), int(record["run_number"]), record["run_id"]
        if not isinstance(run_id, str) or not is_valid_run_id(run_id):
            raise EngineError(
                f"dispatch {job}.{run_number}: run_id {run_id!r} is outside the ss11a uuid4"
                " grammar (DL-118)"
            )
        runs[(job, run_number)] = run_id
    return runs


class ReplayFault(EngineError):
    """A recorded input raised when this build replayed it (period-model ss11). Replay stops
    there, naming the input, and so does every restart: the same build raises at the same
    input. The cause's `code`, if it has one, rides on; the cause is chained."""

    index: int

    def __init__(self, attempt: Attempt, cause: Exception) -> None:
        what = attempt.kind if attempt.kind is not None else "time observation"
        super().__init__(
            f"replay stopped at input {attempt.index} ({what} from"
            f" {attempt.source or 'no source'} at {attempt.at.isoformat()},"
            f" request_id {attempt.request_id}): {type(cause).__name__}: {cause}",
            code=cause.code if isinstance(cause, EngineError) else None,
        )
        self.index = attempt.index


@dataclass
class Replay:
    """Where the records left the state machine (concurrency-model ss2/ss4)."""

    frontiers: Frontiers = field(default_factory=Frontiers)
    decisions: DecisionIndex = field(default_factory=DecisionIndex)
    #: every start a live engine dispatched, or would have: `dispatch_plan` over each applied
    #: input. A run here with no `dispatch` record is a start the previous engine decided and
    #: never launched (DL-102)
    spawns: set[tuple[str, int]] = field(default_factory=set)
    #: the starts of `spawns` whose run no later input ended and no later configuration
    #: removed or retyped, in the order derived: the starts still wanted (DL-551)
    unended: dict[tuple[str, int], None] = field(default_factory=dict)
    #: each job's latest run the replayed records ended: an input ended it, or a configuration
    #: removed or retyped the job (DL-551)
    ended: dict[str, int] = field(default_factory=dict)
    #: the configuration rev the oracle runs once the records are replayed
    rev: int | None = None


#: The trace marker an update's application leaves between the inputs it falls between: the
#: entries after it run under the rev it names (`config_marker`).
CONFIG_MARKER: Final = "CONFIG"


def config_marker(rev: int) -> str:
    """The cause of a `CONFIG` trace marker for configuration rev `rev`."""
    return f"configuration rev {rev}"


#: A store's configuration rows by rev, as a replay reads them at each `segment`.
type Configurations = Callable[[int], Configuration]


def apply_configuration(
    oracle: Oracle, configuration: Configuration, segment: Mapping[str, Any]
) -> tuple[str, ...]:
    """Swap `oracle`'s catalog for `configuration`'s, read under its profile, as the live
    update applied it (`Oracle.replace_catalog`): replay meets the swap where the update's
    `config applied` record stands, between the same two inputs. The attempts the swap owes are
    the segment's `woken` names, never derived from the catalogs; a segment without the key owes
    none (DL-564). The globals it sets are the segment's `seeded` names, each with the value
    `configuration` declares, and a segment without the key sets none (DL-579). Answers the jobs
    it removed, a retyped one included."""
    rev = int(segment["rev"])
    removed, _added = oracle.replace_catalog(
        configuration.catalog,
        **oracle_reading(configuration.profile),
        woken=update_wakes(segment.get("woken") or (), rev),
        seeded=update_seeds(segment.get("seeded") or (), configuration.catalog, rev),
        schedule_at=datetime.fromisoformat(segment["at"]),
        schedule_faults=read_faults(segment),
    )
    settlements = tuple(
        ScheduleSettlement.model_validate(item)
        for item in (segment.get("schedule_settlements") or ())
    )
    if settlements != tuple(oracle.store.schedule_settlements):
        raise EngineError(
            f"replay diverged at configuration rev {rev}: schedule settlement changed"
        )
    if (segment.get("schedule_revisions") or {}) != oracle.schedule_swap_revisions:
        raise EngineError(f"replay diverged at configuration rev {rev}: schedule revisions changed")
    return removed


def replay_inputs(
    oracle: Oracle,
    records: list[dict[str, Any]],
    *,
    machines: Executor | None = None,
    frontiers: Frontiers | None = None,
    rev: int | None = None,
    configs: Configurations | None = None,
) -> Replay:
    """Apply the recorded attempts through `oracle` in admission order, each under its durable
    decision (concurrency-model ss4): a rejected attempt applies its time half only, and an
    applied one is fed without re-deciding, so this build reproduces the record's history and
    not the one its current gate would write. `frontiers` is where a snapshot left the log, when
    replay continues one.

    `rev` is the configuration rev `oracle` runs. A `segment` naming another rev is an update
    the engine applied there, and the oracle swaps to that rev's configuration (`configs`) before
    the next input; a store that applied one and a replay given no `configs` is refused.

    An attempt and its decision are one transaction, so an attempt with no decision means the
    store disagrees with itself and is refused. Each applied input's starts are derived as the
    live engine plans them (`spawns`), from the starts its own trace decided and did not end
    (DL-550, DL-551), for every catalog job that is not a box. The fold that reads them starts
    from the run numbers of the rows the replay starts from. A start stays `unended` until a
    later input ends its run or a configuration removes or retypes its job (DL-551).

    An input that raises stops the replay with a `ReplayFault` that names it; a
    `StatechartError` stops it as itself, naming the input."""
    decisions = read_decisions(records, machines)
    replay = Replay(decisions=decisions, frontiers=frontiers or Frontiers(), rev=rev)

    def startable() -> frozenset[str]:
        return frozenset(
            name for name, job_ir in oracle.catalog.jobs.items() if job_ir.job_type != "BOX"
        )

    dispatchable = startable()
    # the ghost-run gate starts where the oracle's rows do: a snapshot is taken only when every
    # start it covers has its `dispatch` or its `dispatch_pending`, so a STARTING overwrite of a
    # run the snapshot holds plans no second start (DL-234)
    dispatched = {job: rt.run_number for job, rt in oracle.store.job.items() if rt.run_number}
    for record in records:
        if record.get("rec") == "job_stop":
            owners, waiting = _read_stop_projection(record)
            _project_stop_owners(oracle, owners if waiting else (), owners)
            continue
        if record.get("rec") == "segment":
            found = int(record["rev"])
            if replay.rev is None:
                replay.rev = found
            elif found != replay.rev:
                if configs is None:
                    raise EngineError(
                        f"the store applied configuration rev {found} and this replay has no"
                        " configurations to read it from"
                    )
                removed = apply_configuration(oracle, configs(found), record)
                # a removed or retyped job's row ended between the inputs (DL-551)
                replay.unended = {key: None for key in replay.unended if key[0] not in removed}
                store = oracle.store
                for job in removed:
                    row = store.job.get(job) or store.tombstones[job]
                    replay.ended[job] = max(replay.ended.get(job, 0), row.run_number)
                # the trace says where the rev moved, as the live application's does
                oracle.mark(
                    datetime.fromisoformat(record["at"]), CONFIG_MARKER, config_marker(found)
                )
                replay.rev = found
                dispatchable = startable()
            continue
        attempt = _attempt_of(record)
        if attempt is None:
            continue
        durable = decisions.for_index(attempt.index)
        if durable is None:
            raise EngineError(
                f"input {attempt.index} has no decision: an attempt and its decision are one"
                " transaction, so the store disagrees with itself"
            )
        resume = attempt.schedule if isinstance(attempt.schedule, ScheduleResume) else None
        if resume is not None and resume.configuration not in (None, replay.rev):
            raise EngineError(f"RESUME probe configuration differs at input {attempt.index}")
        try:
            applied = apply_attempt(oracle, attempt, decided=durable)
        except StatechartError as exc:
            raise _at_input(exc, attempt)
        except Exception as exc:
            raise ReplayFault(attempt, exc) from exc
        plan = dispatch_plan(
            applied.emitted,
            dispatched=dispatched,
            live={},
            dispatchable=dispatchable,
            starts=applied.starts,
        )
        for job, run_number in sorted(applied.ended):
            replay.unended.pop((job, run_number), None)
            replay.ended[job] = max(replay.ended.get(job, 0), run_number)
        for _kind, job, run_number in plan:  # with no live run, a plan holds starts only
            dispatched[job] = max(dispatched.get(job, 0), run_number)
            replay.spawns.add((job, run_number))
            replay.unended[(job, run_number)] = None
        replay.frontiers = replay.frontiers.admit(attempt.at, resume=resume).record(
            attempt.index, resume=resume
        )
    return replay


@dataclass(frozen=True)
class StoreReplay:
    """A reader's replay of one store (`replay_store`): the oracle it left, the replay, the wire
    records it fed, and the snapshot it started from (None for a replay from genesis)."""

    oracle: Oracle
    replay: Replay
    records: list[dict[str, Any]]
    anchor: Snapshot | None
    #: each record the replay left out because it does not read, by seq (`read_offline`)
    damaged: list[tuple[int, str]] = field(default_factory=list)


def load_configuration(store: Store, rev: int, *, where: str) -> Configuration:
    """The store's configuration row `rev`, read against the digest stored with it, or refused
    naming `where` and the rev: bytes whose sha256 is not their recorded digest are not read
    (DL-585)."""
    try:
        data, digest = store.get_config_row(rev)
    except KeyError as exc:
        raise EngineError(f"{where}: the store holds no configuration rev {rev}") from exc
    except CanonError as exc:  # text where the store keeps bytes
        raise EngineError(
            f"{where}: unreadable configuration rev {rev}: {exc}; {STORED_REMEDY}"
        ) from exc
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise EngineError(
            f"{where}: configuration rev {rev} does not match its recorded digest {digest!r};"
            f" {STORED_REMEDY}"
        )
    return Configuration.from_bytes(data, where=f"{where}: configuration rev {rev}")


def replay_store(store: Store, *, where: str, fallback: Configuration | None = None) -> StoreReplay:
    """Replay a store for a reader, through a fresh oracle over the configuration it ran first,
    read under that configuration's profile, swapping to each configuration an update applied
    where its `segment` stands. A store whose oldest records were pruned, or which was converted
    from the state before (`meta.cutover_seq`, DL-601), replays from its latest snapshot, as a
    restart does, under the snapshot's configuration, and its trace covers what follows the
    snapshot; a pruned store with no snapshot, or with one another state version wrote, is
    refused by name. `fallback` stands in for a store that holds no configuration row yet. The
    records are read as a restart reads its tail (`read_offline`): a record the replay needs
    that does not read is refused by name, any other is left out and named in `damaged`
    (DL-585)."""
    meta = store.meta()
    version = meta.get("state_version")
    if version is not None and version != str(STATE_MACHINE_VERSION):
        raise EngineError(f"{where}: state version {version} requires its own replay build")
    try:
        first = next(iter(store.read_from(0)), None)
    except UnreadableRecord as exc:
        raise StoredStateRefused(where, f"journal record at seq {exc.seq}", exc) from exc
    anchor: Snapshot | None = None
    # the records another state wrote are never replayed (DL-424, DL-601)
    if CUTOVER_SEQ in meta or (first is not None and first[0] > 1):
        anchor = read_snapshot(store, where=where)
        uncovered = uncovered_cut(meta, None if anchor is None else anchor.seq)
        if uncovered is not None:
            raise EngineError(f"{where}: {uncovered}")
        if anchor is None:
            raise EngineError(
                f"{where}: the store's oldest records are pruned and it holds no snapshot to"
                " replay from"
            )
    after = 0 if anchor is None else anchor.seq
    # the tail is folded over empty tables, so the anchor the caller reads keeps its own

    def configs(found: int) -> Configuration:
        return load_configuration(store, found, where=where)

    read = read_offline(
        store,
        after,
        where=where,
        configs=configs,
        open_table=None if anchor is None else anchor.open,
    )
    records = read.wires
    # the first record has passed its check above when the replay starts at genesis
    rev = first_rev(store) if anchor is None else anchor.config_rev
    if fallback is not None and first is None and anchor is None:
        # a store with no record and no snapshot holds no configuration of its own yet
        configuration = fallback.model_copy()
    else:
        configuration = load_configuration(store, rev, where=where)
    catalog = configuration.catalog
    reading = oracle_reading(configuration.profile)
    if anchor is None:
        oracle = Oracle(catalog, **reading)
    else:
        oracle = restore_oracle(catalog, anchor.rows, **reading)
    replay = replay_inputs(
        oracle,
        records,
        frontiers=None if anchor is None else anchor.frontiers,
        rev=rev,
        configs=configs,
    )
    return StoreReplay(oracle, replay, records, anchor, read.damaged)


def first_rev(store: Store) -> int:
    """The configuration rev a store's records open with: genesis's `config applied`, the
    first record. A store with none yet runs its lowest rev."""
    for _, record in store.read_from(0):
        if record.kind == "config" and record.payload.get("event") == "applied":
            return int(record.payload["rev"])
        break
    return 1


def _at_input(exc: StatechartError, attempt: Attempt) -> StatechartError:
    """A statechart error met in replay, with the input it met added to its report, as a
    `ReplayFault` names the input (period-model ss11)."""
    exc.facts.append(("input", f"{attempt.index}: {describe_input(attempt)}"))
    return exc


def restore_oracle(catalog: Any, rows: CarriedRows, **reading: Any) -> Oracle:
    """An oracle over `catalog` holding a snapshot's rows."""
    return Oracle(catalog, carried=rows, **reading)
