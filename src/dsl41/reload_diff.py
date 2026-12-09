"""The reload diff: pure functions over two catalogs (reread, spec-reload steps 2, 3 and 5).

`diff` compares a live `CatalogIR` with a candidate by job name. A job is changed when its
definition hash differs. The hash covers the job's normalized effective definition: the lowered
`JobIR` without positions, plus the normalized definition of every calendar, cycle, machine and
resource it references, plus the estate settings except `job_env`, `kill_signals`,
`fw_default_interval_s` and `job_exec` (DL-447, DL-462, DL-469, DL-586). These remain in the
runtime revision.
A calendar edit changes every referencing job, and `Change` says so.
A change in any other estate setting changes every job.

A kept job whose two records differ only in `sem.initial_status` is seed-only: it is listed in
`unchanged` and in `seed_only`, never in `changed`. The `status:` line seeds a row only when the
row is made, so the edit stops, holds and names nothing by itself (SEM-24, DL-533). Its hash still
moves; `diff(..., seed_rule=False)` classifies it as changed, the rule of a plan stored without
the `seed_only` key.

Positional fields dropped before hashing (they move with whitespace and comments, never with
meaning):

- `JobIR.span`, `MachineIR.span`, `ResourceIR.span`, `CalendarIR.span`, `CycleIR.span`:
  `SourceSpan` (file, lines, byte offsets).
- `CondAttr.span` on `Semantics.condition`, `box_success` and `box_failure`: `SourceSpan`.
- `span` on every node of a condition tree (`StatusAtom`, `ExitCodeAtom`, `GlobalAtom`, `And`,
  `Or`, `Paren`): `CondSpan`, char offsets into the condition text.

`JobIR` carries no comment field: the scanner keeps comments on the AST, and lowering does not
copy them. `VarSite.start` and `end` are offsets into the stored attribute value, not into the
file, so they stay. `Lookback.raw` is the source token and stays: `1:00` and `01:00` are
written differently. No runner code reads it, so a respelling marks the job changed; that is the
safe direction. A redundant `Paren` marks it changed for the same reason.

A reference is a name in a job. The calendar namespace is `schedule.run_calendar` and
`exclude_calendar`, then an extended calendar's `holcal` (a calendar) and `cyccal` (a cycle).
Machines are the comma list in `exec_.machine`, then a pool's member names. Resources are
`resources` groups. A name with no definition hashes as absent, so adding the definition later
changes the job.

`plan_token` takes the candidate as a sequence of (name, bytes) parts: `estate.toml`, the JIL
files in the order the estate names them, and `non-idempotent.toml`; an absent
`non-idempotent.toml` is a part with empty bytes, not a missing part. The function digests the
list of names with the hash of each part, so moving bytes between parts changes the token.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, get_args

from dsl41.canon import digest, hash_over
from dsl41.ir import CatalogIR, JobIR, unquote_jil_value
from pydantic import BaseModel
from dsl41.runner_clock import EngineError

#: The status string a running row carries in the status map.
RUNNING = "RUNNING"

_COND_ATTRS = ("condition", "box_success", "box_failure")

#: Child keys of a dumped condition node that hold more nodes.
_COND_CHILDREN = ("operands", "inner")


@dataclass(frozen=True)
class Change:
    """One changed job. `reason` is set when only a referenced definition changed."""

    name: str
    old_hash: str
    new_hash: str
    reason: str | None = None


@dataclass(frozen=True)
class Plan:
    """The diff of a live catalog and a candidate; every name tuple is sorted.

    `seed_only` is each kept job whose definition differs only in its `status:` line, with its
    two hashes; each is also in `unchanged` (DL-533). `prior_boxes` is (job, live box name or
    None) for each removed or changed job. It lets `running_boxes` see a move out of a box,
    which the candidate alone cannot show.
    `edited_boxes` names the removed jobs that are boxes in the live catalog. A changed box
    whose members stay the same is not structural; the stop path covers it.
    """

    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[Change, ...]
    unchanged: tuple[str, ...]
    prior_boxes: tuple[tuple[str, str | None], ...]
    edited_boxes: tuple[str, ...]
    seed_only: tuple[Change, ...] = ()


def _strip_cond(node: dict[str, Any]) -> None:
    node.pop("span", None)
    for key in _COND_CHILDREN:
        child = node.get(key)
        if isinstance(child, list):
            for item in child:
                _strip_cond(item)
        elif isinstance(child, dict):
            _strip_cond(child)


def _job_record(job: JobIR) -> dict[str, Any]:
    """The lowered job as plain data, without any source position."""
    exclude: dict[str, Any] = {"span": True}
    exclude["sem"] = {attr: {"span": True} for attr in _COND_ATTRS}
    record = job.model_dump(mode="json", exclude=exclude)
    for attr in _COND_ATTRS:
        attr_dump = record["sem"].get(attr)
        if attr_dump is not None:
            _strip_cond(attr_dump["cond"])
    return record


def condition_changed(old: JobIR, new: JobIR) -> bool:
    """Whether the lowered `condition:` of two definitions of a job differs, source positions
    ignored (DL-564)."""
    before: object = _job_record(old)["sem"].get("condition")
    after: object = _job_record(new)["sem"].get("condition")
    return before != after


def _split_machines(raw: str | None) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _references(job: JobIR, catalog: CatalogIR) -> dict[str, dict[str, Any] | None]:
    """Normalized definition of each referenced entity, keyed `kind:name`; None when undefined."""
    refs: dict[str, dict[str, Any] | None] = {}

    def calendar(name: str) -> None:
        key = f"calendar:{name}"
        if key in refs:
            return
        cal = catalog.calendars.get(name)
        refs[key] = None if cal is None else cal.model_dump(mode="json", exclude={"span"})
        if cal is not None and cal.kind == "extended":
            hol = unquote_jil_value(cal.attrs.get("holcal", ""))
            if hol:
                calendar(hol)
            cyc = unquote_jil_value(cal.attrs.get("cyccal", ""))
            if cyc:
                cycle(cyc)

    def cycle(name: str) -> None:
        key = f"cycle:{name}"
        if key not in refs:
            cyc = catalog.cycles.get(name)
            refs[key] = None if cyc is None else cyc.model_dump(mode="json", exclude={"span"})

    def machine(name: str) -> None:
        key = f"machine:{name}"
        if key in refs:
            return
        mach = catalog.machines.get(name)
        refs[key] = None if mach is None else mach.model_dump(mode="json", exclude={"span"})
        if mach is not None:
            for member in mach.members:
                machine(member.name)

    if job.schedule is not None:
        for ref in (job.schedule.run_calendar, job.schedule.exclude_calendar):
            if ref:
                calendar(ref)
    if job.exec_ is not None:
        for name in _split_machines(job.exec_.machine):
            machine(name)
    for group in job.resources:
        key = f"resource:{group.name}"
        res = catalog.resources.get(group.name)
        refs[key] = None if res is None else res.model_dump(mode="json", exclude={"span"})
    return refs


def definition_record(
    job: JobIR, catalog: CatalogIR, estate_settings: Mapping[str, object]
) -> dict[str, Any]:
    """The single normalized hash/difference record (DL-447, DL-462, DL-469, DL-482, DL-586)."""
    return {
        "job": _job_record(job),
        "refs": _references(job, catalog),
        "settings": {
            key: value
            for key, value in estate_settings.items()
            if key not in {"job_env", "kill_signals", "fw_default_interval_s", "job_exec"}
        },
    }


def definition_hash(job: JobIR, catalog: CatalogIR, estate_settings: Mapping[str, object]) -> str:
    """Digest the normalized effective definition, excluding positional data (DL-482)."""
    return digest(definition_record(job, catalog, estate_settings))


_ABSENT = object()
VALUE_LIMIT = 120


@dataclass(frozen=True)
class FieldDifference:
    """One differing field; absent and null remain distinct (DL-482)."""

    path: tuple[str, ...]
    before: Any
    after: Any


def record_difference(
    before: Any, after: Any, path: tuple[str, ...] = ()
) -> tuple[FieldDifference, ...]:
    """Compare hash records; lists and condition trees remain atomic values (DL-482)."""
    if isinstance(before, dict) and isinstance(after, dict) and path[-1:] != ("cond",):
        return tuple(
            change
            for key in sorted(before.keys() | after.keys())
            for change in record_difference(
                before.get(key, _ABSENT), after.get(key, _ABSENT), (*path, key)
            )
        )
    if before is not _ABSENT and after is not _ABSENT:
        if json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True):
            return ()
    return (FieldDifference(path, before, after),)


def _has_model(annotation: Any) -> bool:
    return (isinstance(annotation, type) and issubclass(annotation, BaseModel)) or any(
        _has_model(item) for item in get_args(annotation)
    )


_JOB_SUBMODELS = {
    name for name, field in JobIR.model_fields.items() if _has_model(field.annotation)
}


def difference_label(path: tuple[str, ...]) -> str:
    """Use model field names, omitting structural containers (DL-482)."""
    if path[0] == "job":
        parts = [part for part in path[1:-1] if part not in _JOB_SUBMODELS] + [path[-1]]
        if parts[-1] == "cond":
            parts.pop()
        return ".".join(parts)
    if path[0] == "refs":
        kind, _, name = path[1].partition(":")
        parts = list(path[2:])
        if parts[:1] == ["attrs"]:
            parts = parts[1:]
        return f"{kind} {name}" + (": " + ".".join(parts) if parts else "")
    return "estate setting " + ".".join(path[1:])


def difference_view(change: FieldDifference) -> dict[str, Any]:
    """Bound values and keep environment values out of display data (DL-482)."""

    def shown(value: Any) -> str:
        if value is _ABSENT or value is None:
            return "(unset)"
        text = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        if isinstance(value, str):
            text = text[1:-1]
        return text if len(text) <= VALUE_LIMIT else text[: VALUE_LIMIT - 5] + "[cut]"

    redacted = change.path[:2] == ("settings", "job_env")
    return {
        "field": difference_label(change.path),
        "scope": change.path[0],
        "before": "" if redacted else shown(change.before),
        "after": "" if redacted else shown(change.after),
        "redacted": redacted,
        "complex": isinstance(change.before, (dict, list))
        or isinstance(change.after, (dict, list)),
    }


def _reason(
    changes: tuple[FieldDifference, ...], before: Mapping[str, Any], after: Mapping[str, Any]
) -> str | None:
    """Preserve stored reason text, viewing changed roots with main's equality (DL-482)."""
    if any(change.path[0] == "job" and change.before != change.after for change in changes):
        return None
    old_refs, new_refs = before["refs"], after["refs"]
    reasons = []
    for key in sorted({change.path[1] for change in changes if change.path[0] == "refs"}):
        if old_refs.get(key) == new_refs.get(key):
            continue
        kind, _, name = key.partition(":")
        verb = (
            "no longer referenced"
            if key not in new_refs
            else "now referenced"
            if key not in old_refs
            else "changed"
        )
        reasons.append(f"{kind} {name} {verb}")
    for key in sorted({change.path[1] for change in changes if change.path[0] == "settings"}):
        if before["settings"].get(key, _ABSENT) != after["settings"].get(key, _ABSENT):
            reasons.append(f"estate setting {key} changed")
    return "; ".join(reasons)


def _without_seed(record: Mapping[str, Any]) -> dict[str, Any]:
    """`record` with the job's `sem.initial_status` blanked (DL-533)."""
    job = dict(record["job"])
    job["sem"] = {**job["sem"], "initial_status": None}
    return {**record, "job": job}


def own_definition_changed(old: JobIR, new: JobIR) -> bool:
    """Compare the job's lowered definition, with its seed and source positions left out."""
    before = _without_seed({"job": _job_record(old)})
    after = _without_seed({"job": _job_record(new)})
    return before != after


def retyped_jobs(live: CatalogIR, candidate: CatalogIR) -> frozenset[str]:
    """The names in both catalogs whose job type differs."""
    return frozenset(
        name
        for name in live.jobs.keys() & candidate.jobs.keys()
        if live.jobs[name].job_type != candidate.jobs[name].job_type
    )


def diff(
    live: CatalogIR,
    candidate: CatalogIR,
    live_settings: Mapping[str, object],
    candidate_settings: Mapping[str, object],
    *,
    seed_rule: bool = True,
) -> Plan:
    """Compare by job name: added, removed, changed (hash differs), unchanged.

    A settings difference, except `job_env`, `kill_signals`, `fw_default_interval_s` and
    `job_exec`, changes every kept job (DL-447, DL-462, DL-469, DL-586). A job whose type
    changes (CMD, BOX, FW) is another job under the same name: it is in both removed and added,
    so the update retires the old row and admits a new one. Under `seed_rule`, a kept job whose
    records are equal once `initial_status` is blanked on both sides is unchanged and seed-only;
    without it, that job is changed, as a plan stored without `seed_only` recorded it (DL-533).
    """
    live_names = live.jobs.keys()
    cand_names = candidate.jobs.keys()
    retyped = retyped_jobs(live, candidate)
    added = tuple(sorted((cand_names - live_names) | retyped))
    removed = tuple(sorted((live_names - cand_names) | retyped))
    changed: list[Change] = []
    unchanged: list[str] = []
    seed_only: list[Change] = []
    prior: list[tuple[str, str | None]] = [(name, live.jobs[name].box.box_name) for name in removed]
    for name in sorted((live_names & cand_names) - retyped):
        old, new = live.jobs[name], candidate.jobs[name]
        old_record = definition_record(old, live, live_settings)
        new_record = definition_record(new, candidate, candidate_settings)
        old_hash = digest(old_record)
        new_hash = digest(new_record)
        if old_hash == new_hash:
            unchanged.append(name)
            continue
        # only jobs whose seeds differ can be seed-only; any other differing job is changed
        # without a second comparison (DL-533)
        if (
            seed_rule
            and old.sem.initial_status != new.sem.initial_status
            and digest(_without_seed(old_record)) == digest(_without_seed(new_record))
        ):
            unchanged.append(name)
            seed_only.append(Change(name, old_hash, new_hash))
            continue
        changed.append(
            Change(
                name,
                old_hash,
                new_hash,
                _reason(record_difference(old_record, new_record), old_record, new_record),
            )
        )
        prior.append((name, old.box.box_name))
    return Plan(
        added=added,
        removed=removed,
        changed=tuple(changed),
        unchanged=tuple(unchanged),
        prior_boxes=tuple(sorted(prior)),
        edited_boxes=tuple(name for name in removed if live.jobs[name].job_type == "BOX"),
        seed_only=tuple(seed_only),
    )


def running_boxes(plan: Plan, candidate: CatalogIR, status: Mapping[str, str]) -> tuple[str, ...]:
    """Boxes the plan edits structurally while `status` says the box is RUNNING.

    A box is edited when its member set changes (a member is added, a member is removed, or a
    changed job moves in or out) or when the plan removes the box itself. A box whose own
    attributes or referenced calendar change, with the same members, is not flagged here.
    """
    touched: set[str] = set(plan.edited_boxes)
    for name in plan.added:
        box = candidate.jobs[name].box.box_name
        if box is not None:
            touched.add(box)
    prior = dict(plan.prior_boxes)
    for name in plan.removed:
        old_box = prior.get(name)
        if old_box is not None:
            touched.add(old_box)
    for change in plan.changed:
        old_box = prior.get(change.name)
        new_box = candidate.jobs[change.name].box.box_name
        if old_box != new_box:
            touched.update(box for box in (old_box, new_box) if box is not None)
    return tuple(sorted(box for box in touched if status.get(box) == RUNNING))


def catalog_hash_v2(catalog: CatalogIR) -> str:
    """`"sha256:..."` over the canonical form of `catalog`, `meta` projected to
    `{source_files}`: the catalog hash an applied configuration records (DL-424 keeps it). It is
    the one catalog hash of a run root: the configuration row, the scheduler and the update all
    read it."""
    payload = catalog_payload(catalog)
    payload["meta"] = {"source_files": list(catalog.meta.source_files)}
    return hash_over(payload)


def catalog_payload(catalog: CatalogIR) -> dict[str, Any]:
    """`catalog` as the JSON value its canonical form is taken over.

    The serializer refuses a condition nested deeper than about 250 grouping levels, so a run
    root holds none deeper (DL-351)."""
    try:
        return catalog.model_dump(mode="json")
    except ValueError as exc:
        if "depth exceeded" not in str(exc):
            raise
        raise EngineError(
            "the catalog nests a condition deeper than its hash serializes"
            " (about 250 levels of grouping); flatten the grouping or split"
            " the condition (period-model ss1.1)"
        ) from exc


def plan_token(parts: Sequence[tuple[str, bytes]], live_rev: int) -> str:
    """Hex digest of the candidate's named parts and the live catalog revision.

    `parts` is the whole candidate as (name, bytes): `estate.toml`, the JIL files in order, and
    `non-idempotent.toml` (empty bytes when absent). The token names a directory, so it carries
    no algorithm prefix and no colon.
    """
    full = digest(
        {
            "parts": [
                {"name": name, "sha256": hashlib.sha256(data).hexdigest()} for name, data in parts
            ],
            "live_rev": live_rev,
        }
    )
    return full.removeprefix("sha256:")


__all__ = [
    "RUNNING",
    "Change",
    "Plan",
    "catalog_hash_v2",
    "definition_hash",
    "diff",
    "plan_token",
    "retyped_jobs",
    "running_boxes",
]
