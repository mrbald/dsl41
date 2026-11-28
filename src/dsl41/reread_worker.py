"""Engine-owned source preparation in a separate interpreter (DL-463)."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from dsl41.engine_charts import UPDATE_STOP, AttemptOutcome
from dsl41.ir import CatalogIR, check_ir_version
from dsl41.lint import lint_summary_lines
from dsl41.main_config import fingerprint, policy_report, prepare
from dsl41.reload_diff import (
    FieldDifference,
    definition_record,
    difference_view,
    diff,
    record_difference,
    running_boxes,
)
from dsl41.runner_attempts import follow_up_plan
from dsl41.reload_plan import (
    Live,
    Preparation,
    RereadRefused,
    candidate_refusal,
    preflight_items,
    reread,
    stop_runs,
    stop_set,
    tree_active,
)


# Leave room for the engine-state advice added after the worker answers (DL-482).
DIFFERENCE_BYTE_BUDGET = 1024 * 1024


class _DifferenceBudget:
    """Bound serialized difference data, including grouped job memberships (DL-482)."""

    def __init__(self, metadata: dict[str, Any]) -> None:
        reasons = metadata["blocked"]
        metadata["blocked"] = [
            reason if len(reason) <= 120 else reason[:115] + "[cut]" for reason in reasons[:20]
        ]
        if len(reasons) > 20:
            metadata["blocked"].append(
                f"{len(reasons) - 20} more blocking finding"
                + ("" if len(reasons) == 21 else "s")
                + " not shown"
            )
        self.result = {**metadata, "groups": [], "omitted": 0}
        self.groups: dict[str, dict[str, Any]] = {}
        self.used = len(json.dumps(self.result).encode()) + 512
        self.full = False

    def add(self, change: Any, job: str | None) -> None:
        if self.full:
            self.result["omitted"] += 1
            return
        view = difference_view(change)
        key = json.dumps(view, sort_keys=True)
        group = self.groups.get(key)
        cost = (
            len(json.dumps(job).encode()) + 2
            if group is not None
            else len(json.dumps({**view, "jobs": [job] if job is not None else []}).encode()) + 2
        )
        if self.used + cost > DIFFERENCE_BYTE_BUDGET:
            self.full = True
            self.result["omitted"] += 1
            return
        self.used += cost
        if group is None:
            group = {**view, "jobs": []}
            self.groups[key] = group
            self.result["groups"].append(group)
        if job is not None:
            group["jobs"].append(job)


def preparation(candidate: Any, live: Live) -> Preparation:
    """The one preparation of `candidate` against `live` that `run` builds and passes down: the
    difference, its stop set, the policy report, the preflight at no start time and the check's
    refusal, each computed once (DL-573). The order is the preview's."""
    plan = diff(live.catalog, candidate.catalog, live.settings, candidate.settings)
    stop = stop_set(plan, live)
    policy, report = policy_report(candidate)
    items = tuple(preflight_items(candidate, None, live.path_environment))
    refusal = candidate_refusal(candidate, live, policy, report, items)
    return Preparation(plan, stop, policy, report, items, refusal)


def definition_changes(
    candidate: Any,
    live: Live,
    *,
    reported: Sequence[str] = (),
    source_fingerprint: dict[str, str] | None = None,
    prepared: Preparation | None = None,
) -> dict[str, Any]:
    """Stream bounded differences; settings have no affected-job attribution (DL-482). The
    blocked reasons are the preparation's refusal (DL-573)."""
    if prepared is None:
        prepared = preparation(candidate, live)
    settings: list[FieldDifference] = []
    for change in record_difference(live.settings, candidate.settings, ("settings",)):
        if change.path == ("settings", "job_env"):
            before_env = change.before if isinstance(change.before, Mapping) else {}
            after_env = change.after if isinstance(change.after, Mapping) else {}
            settings.extend(record_difference(before_env, after_env, change.path))
        else:
            settings.append(change)
    blocked = () if prepared.refusal is None else prepared.refusal.findings
    existing = set(reported)
    reasons = [reason for reason in blocked if reason not in existing]
    repeated = sum(reason in existing for reason in blocked)
    if repeated:
        reasons.append(
            f"{repeated} blocking finding"
            + (" is" if repeated == 1 else "s are")
            + " reported on stderr"
        )
    budget = _DifferenceBudget(
        {
            "blocked": reasons,
            "settings_changed": bool(settings),
            "sources_changed": fingerprint(candidate) != source_fingerprint
            if source_fingerprint
            else None,
        }
    )
    for change in settings:
        budget.add(change, None)
    for name in sorted(live.catalog.jobs.keys() & candidate.catalog.jobs.keys()):
        before = definition_record(live.catalog.jobs[name], live.catalog, live.settings)
        after = definition_record(
            candidate.catalog.jobs[name], candidate.catalog, candidate.settings
        )
        before["settings"], after["settings"] = {}, {}
        changes = record_difference(before, after)
        direct = any(change.path[0] == "job" for change in changes)
        for change in changes:
            if (
                change.path[0] == "refs"
                and direct
                and (change.path[1] not in before["refs"] or change.path[1] not in after["refs"])
            ):
                continue
            budget.add(change, name)
    return budget.result


def _seed_values(live: CatalogIR, candidate: CatalogIR, name: str) -> dict[str, str]:
    """The display strings of a seed-only job's two `status:` values (DL-482, DL-533)."""
    view = difference_view(
        FieldDifference(
            ("job", "sem", "initial_status"),
            live.jobs[name].sem.initial_status,
            candidate.jobs[name].sem.initial_status,
        )
    )
    return {"before": view["before"], "after": view["after"]}


def _tree_active(candidate: Any, live: Live, prepared: Preparation) -> tuple[str, ...]:
    """The `tree_active` refusal the update would give, from the same function and inputs as
    its admission; none when its preparation refuses first (a blocking lint finding, changed
    host launch settings, a preflight ERROR), as the update meets that refusal before it
    reaches the admission (DL-559)."""
    if prepared.refusal is not None:
        return ()
    stops = tuple(stop_runs(prepared.plan, live, prepared.stop))
    return tree_active(live.catalog, candidate.catalog, live.status, live.owned, stops)


def _watch(live: Live, name: str) -> str:
    """What the application chooses for a kept file watch's stop: the interruption rule it
    replaces the watch with, read for the attempt that stop selects, its row's run and that
    run's open attempt's ordinal (`Live.ordinals`): `hold` at the attempt limit, else `rerun`
    (DL-485, DL-566). A watch is never marked (L025), and a stop of its live row is never
    `none`."""
    run = live.runs.get(name, 0)
    plan = follow_up_plan(
        AttemptOutcome("stopped", cause=UPDATE_STOP),
        job=name,
        run_number=run,
        attempt=live.ordinals.get(name, 1),
        in_catalog=True,
        live_run=(run, str(live.status.get(name))),
        marked=False,
    )
    return plan.kind


def preview(
    candidate: Any,
    live: Live,
    *,
    include_definition_changes: bool = True,
    source_fingerprint: dict[str, str] | None = None,
    prepared: Preparation | None = None,
) -> dict[str, Any]:
    """A passive diff and the forecast at reread time, never an admission (DL-463), from the
    preparation `run` built (DL-573)."""
    if prepared is None:
        prepared = preparation(candidate, live)
    plan = prepared.plan
    marked = candidate.metadata["non_idempotent"]
    stops = list(prepared.stop)
    changed: list[dict[str, Any]] = [
        {"name": item.name, "reason": item.reason} for item in plan.changed
    ]
    structural = running_boxes(
        plan, candidate.catalog, {name: "RUNNING" for name in live.catalog.jobs}
    )
    changed += [
        {"name": name, "reason": "membership"}
        for name in structural
        if name not in plan.removed and name not in {item.name for item in plan.changed}
    ]
    # an update restarts no box, so every effect is a stop's (DL-559)
    effects = [
        {
            "job": name,
            "action": "hold"
            if name in marked and name not in plan.removed
            else "remove"
            if name in plan.removed
            else _watch(live, name)
            if candidate.catalog.jobs[name].job_type == "FW"
            else "rerun",
        }
        for name in stops
    ]
    actions = {item["job"]: item["action"] for item in effects}
    marks = {
        item["name"]: {"change": "changed", "action": actions.get(item["name"])} for item in changed
    }
    marks.update(
        {name: {"change": "removed", "action": actions.get(name)} for name in plan.removed}
    )
    refused = _tree_active(candidate, live, prepared)
    messages: list[str] = []
    summary: list[str] = []
    suffix: list[str] = []
    policy, report = prepared.policy, prepared.report
    messages = [policy.describe(), *[item.render() for item in report.violations]]
    if include_definition_changes:
        summary = [
            policy.describe(),
            *lint_summary_lines(
                report.violations,
                blocks=policy.blocks,
                config_path=candidate.metadata["config_path"],
            ),
        ]
    if live.launch != candidate.metadata["launch"]:
        suffix.append("host launch settings changed; restart before update")
    suffix.extend(
        f"preflight {item.severity} [{item.code}]"
        f"{f' {item.job}' if item.job else ''}: {item.message}"
        for item in prepared.preflight
    )
    messages.extend(suffix)
    old = {name: job.span.file for name, job in live.catalog.jobs.items() if job.span}
    origins = candidate.metadata["origins"]
    sources = [
        {"job": name, "before": old.get(name), "after": origins.get(name)}
        for name in dict.fromkeys(
            [
                *plan.added,
                *plan.removed,
                *[item["name"] for item in changed],
                *[item.name for item in plan.seed_only],
                *[name for name in plan.unchanged if old.get(name) != origins.get(name)],
            ]
        )
    ]
    # A seed-only job is counted on its own, not as changed or unchanged; its forecast is an
    # unchanged job's (DL-533).
    seeds = [
        {"name": item.name, **_seed_values(live.catalog, candidate.catalog, item.name)}
        for item in plan.seed_only
    ]
    result = {
        "added": list(plan.added),
        "removed": list(plan.removed),
        "changed": changed,
        "seed_only": seeds,
        "unchanged": len(
            set(plan.unchanged)
            - {item["name"] for item in changed}
            - {item["name"] for item in seeds}
        ),
        "stop": stops,
        "effects": effects,
        "update_refusal": {"code": "tree_active", "names": list(refused)} if refused else None,
        "marks": marks,
        "restored": [
            {"name": name, "flags": list(live.tombstones[name])}
            for name in plan.added
            if live.tombstones.get(name)
        ],
        "non_idempotent": [
            {"job": name, "reason": marked[name]} for name in stops if name in marked
        ],
        "lint_messages": messages,
        "diagnostics": candidate.metadata["diagnostics"],
        "source_changes": sources,
        "settings_sources": list(
            dict.fromkeys(
                record["path"]
                for record in candidate.metadata["records"]
                if live.settings != candidate.settings
            )
        ),
    }

    if include_definition_changes:
        result["lint_summary"] = [*summary, *suffix]
        result["definition_changes"] = definition_changes(
            candidate,
            live,
            reported=[*messages, *result["diagnostics"]],
            source_fingerprint=source_fingerprint,
            prepared=prepared,
        )
    return result


#: The engine and this worker are different builds when their IR-F versions differ: the package
#: was replaced under a running engine. The installed build refuses that engine's root, so the
#: remedy is the engine's own build or a fresh root (DL-561).
_WORKER_REMEDY = (
    "The engine runs another build than this worker: reread with the worker of the build the"
    " engine runs, or drain that engine and start the installed build on a fresh run root"
)


def _unchanged(candidate: Any, request: dict[str, Any]) -> bool:
    """Whether the candidate is wholly the applied configuration under the live profile, by the
    rule an update's admission uses (`runner_update.equal_to_applied`, DL-478); a `reread` of
    it stages nothing (DL-569)."""
    import base64

    from dsl41.idempotence import Exceptions
    from dsl41.runner_config import Configuration, RuntimeProfile
    from dsl41.runner_update import OpenedPlan, configuration_of, equal_to_applied

    profile = request["profile"]
    live = None if profile is None else RuntimeProfile.model_validate(profile)
    applied = Configuration.from_bytes(
        base64.b64decode(request["applied"]), where="the applied configuration"
    )
    opened = OpenedPlan({}, candidate, Exceptions(candidate.metadata["non_idempotent"]))
    return equal_to_applied(applied, configuration_of(opened, live or RuntimeProfile()), live)


def run(request: dict[str, Any]) -> dict[str, Any]:
    """One preparation (DL-463, DL-569). The candidate is the disk's, or with `plan` the
    captured bytes of that stored plan. With `update` the plan is checked and stored for the
    admission; with `stage` a disk read that passes the same checks and is not wholly the
    applied configuration is stored too, and its token and source baseline are returned. The
    check, the policy report, the preflight, the difference and the stop set are computed once,
    in `preparation`, for the preview and the stored plan alike (DL-573)."""
    from dsl41.main_config import source_baseline
    from dsl41.runner_update import open_plan

    raw = request["live"]
    # the engine's catalog is read as a stored one is (DL-561)
    check_ir_version(raw["catalog"], where="reread: the engine's catalog", remedy=_WORKER_REMEDY)
    live = Live(**{**raw, "catalog": CatalogIR.model_validate(raw["catalog"])})
    root = Path(request["run_root"])
    path = Path(request["source"])
    named = request.get("plan")
    candidate = prepare(path) if named is None else open_plan(root, named).estate
    prepared = preparation(candidate, live)
    result = {
        "ok": True,
        "live_rev": live.revision,
        "source": {"kind": "main", "path": str(path)},
        # the stored plan this answer was read from, which the engine checks (DL-569)
        **({} if named is None else {"plan": named}),
        "preview": preview(
            candidate,
            live,
            include_definition_changes=not request["update"],
            source_fingerprint=request.get("source_fingerprint"),
            prepared=prepared,
        ),
    }
    if request["update"]:
        stored = reread(live, root / "plans", candidate=candidate, prepared=prepared)
        open_plan(root, stored.token)
        result["token"] = stored.token
    elif request.get("stage") and not _unchanged(candidate, request):
        try:
            stored = reread(live, root / "plans", candidate=candidate, prepared=prepared)
        except RereadRefused:
            # the preview's `blocked` gives the reasons; nothing is staged (DL-569)
            return result
        result["token"] = stored.token
        result["sources"] = source_baseline(candidate)
    return result


def answer(request: dict[str, Any]) -> dict[str, Any]:
    """The worker's answer to one request: `run`'s, or its refusal or failure as codes."""
    try:
        return run(request)
    except RereadRefused as exc:
        return {"ok": False, "code": "invalid_argument", "error": "; ".join(exc.findings)}
    except Exception as exc:
        return {"ok": False, "code": "engine_error", "error": str(exc)}


def main() -> None:
    result_fd = os.dup(1)
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
    reply = answer(json.load(sys.stdin))
    with os.fdopen(result_fd, "w") as output:
        json.dump(reply, output)
        output.write("\n")


if __name__ == "__main__":
    main()
