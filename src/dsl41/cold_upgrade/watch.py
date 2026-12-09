"""Own the maintenance holds and post-cut watcher requests."""

from __future__ import annotations

import fcntl
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from dsl41.runner_control import roundtrip

from . import storage as store
from .cli import Site, _service_record, _verified
from .storage import Json

BUSY = frozenset({"STARTING", "RUNNING", "QUE_WAIT"})


def ask(site: Site, cmd: str, **fields: object) -> Json:
    return roundtrip(site.root / "control.sock", {"cmd": cmd, **fields})


def _status(site: Site, baseline: str | None = None, *, job: str | None = None) -> Json:
    status = ask(site, "status", **({} if job is None else {"job": job}))
    store.require(status.get("ok") and status.get("engine") == "RUNNING", "engine is not ready")
    if baseline is not None:
        store.require(status["baseline_id"] == baseline, "control baseline changed")
    return status


def _event(status: Json, job: str, verb: str) -> Json:
    return {
        "verb": verb,
        "payload": {"job": job},
        "request_id": uuid4().hex,
        "baseline_id": status["baseline_id"],
        "expect": {f"job:{job}": status["jobs"][job]["state_rev"]},
    }


def _applied(response: Json, event: Json) -> None:
    store.require(
        response.get("decision") == "applied" and response.get("request_id") == event["request_id"],
        f"{event['verb']} did not apply: {response.get('code') or response.get('reason')}",
    )


def _active_meta(site: Site) -> dict[str, str]:
    path = site.root / "engine.db"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return store.meta(db)


def _hold_row(status: Json, job: str) -> Json:
    row = status["jobs"].get(job)
    if not isinstance(row, dict) or row.get("job_type") is None:
        raise RuntimeError(f"unknown hold job {job!r}")
    return row


def _check_held_jobs(jobs: Json, status: Json) -> None:
    for job, entry in jobs.items():
        if "owned" not in entry:
            continue
        row = _hold_row(status, job)
        store.require(
            row["on_hold"] and (not entry["owned"] or row["run_number"] == entry["run"]),
            f"{job}: maintenance hold or run changed",
        )


def holds(site: Site) -> Json:
    site.create_state()
    with (
        store.lock(site.path("service.lock"), fcntl.LOCK_SH),
        store.lock(site.path("actions.lock")),
    ):
        store.require(not site.path("source.json").exists(), "v29 holds are sealed for conversion")
        site.runtime(False)
        meta = _active_meta(site)
        store.require(meta["state_version"] == "29", "maintenance holds require the v29 engine")
        status = _status(site, meta["baseline_id"])
        path = site.path("holds.json")
        plan = (
            store.json_file(path)
            if path.exists()
            else {"site": site.binding(), "baseline": status["baseline_id"], "jobs": {}}
        )
        store.require(
            plan["site"] == site.binding() and plan["baseline"] == status["baseline_id"],
            "maintenance hold plan names a different source",
        )
        jobs = plan["jobs"]
        _check_held_jobs(jobs, status)
        unfinished = [job for job in site.hold_jobs if "owned" not in jobs.get(job, {})]
        waiting = []
        for job in unfinished:
            selected = _status(site, plan["baseline"], job=job)
            row = _hold_row(selected, job)
            entry = jobs.setdefault(job, {"refusals": []})
            if "event" not in entry:
                if row["on_hold"]:
                    entry["owned"] = False
                    store.persist(path, plan)
                    continue
                if row["status"] in BUSY or row.get("attempt") or row.get("watching"):
                    waiting.append(job)
                    continue
                entry.update(run=row["run_number"], event=_event(selected, job, "ON_HOLD"))
                store.persist(path, plan)
            if "decision" not in entry:
                event = entry["event"]
                decision = ask(site, "sendevent", **event)
                stale = (
                    decision.get("decision") == "rejected"
                    and decision.get("code") == "precondition_failed"
                )
                if not stale:
                    _applied(decision, event)
                ignored = not stale and f"job:{job}" not in decision["revisions"]
                if stale or ignored:
                    store.require(
                        decision.get("request_id") == event["request_id"],
                        "hold reply names another request",
                    )
                    entry["refusals"].append(
                        {
                            "event": entry.pop("event"),
                            "index": decision["index"],
                            "reason": "stale" if stale else "ignored while live",
                        }
                    )
                    store.persist(path, plan)
                    waiting.append(job)
                    continue
                entry.update(owned=True, decision=decision["index"])
                store.persist(path, plan)
        if unfinished:
            _check_held_jobs(jobs, _status(site, plan["baseline"]))
        plan["waiting"] = waiting
        plan["complete"] = not waiting
        store.persist(path, plan)
        return plan


def check_holds(site: Site, identity: Json) -> None:
    if not site.hold_jobs:
        return
    plan = store.json_file(site.path("holds.json"))
    store.require(
        plan.get("complete")
        and plan["site"] == site.binding()
        and plan["baseline"] == identity["baseline_id"]
        and set(plan["jobs"]) == set(site.hold_jobs),
        "maintenance holds do not match the eligible source",
    )
    with store.inspect(site.root / "engine.db") as live:
        for job, entry in plan["jobs"].items():
            row = identity["job_cut"][job]
            store.require(row["held"], f"{job}: expected the hold at the cut")
            if job in site.force_watchers:
                store.require(row["watcher"], f"{job}: force kickoff requires a file watcher")
            if not entry["owned"]:
                continue
            store.require(
                row["run"] == entry["run"], f"{job}: run advanced after its maintenance hold"
            )
            receipt = live.execute(
                "SELECT seq, payload FROM journal WHERE kind = 'decision' AND request_id = ?",
                (entry["event"]["request_id"],),
            ).fetchone()
            store.require(
                receipt is not None and json.loads(receipt[1])["index"] == entry["decision"],
                f"{job}: maintenance hold receipt is no longer retained",
            )
            assert receipt is not None
            hold = live.execute(
                "SELECT t.seq FROM transitions AS t JOIN journal AS j USING (seq)"
                " WHERE t.job = ? AND t.transition = 'ON_HOLD' AND j.kind = 'input'"
                " AND t.seq < ? AND json_extract(j.payload, '$.request_id') = ?",
                (job, receipt[0], entry["event"]["request_id"]),
            ).fetchone()
            store.require(
                hold is not None, f"{job}: no retained transition establishes hold ownership"
            )
            assert hold is not None
            changed = live.execute(
                "SELECT 1 FROM transitions WHERE job = ? AND seq > ?"
                " AND transition IN ('ON_HOLD', 'OFF_HOLD') LIMIT 1",
                (job, hold[0]),
            ).fetchone()
            covered = live.execute(
                "SELECT 1 FROM transitions_coverage WHERE covered = 1 AND first_seq <= ? AND last_seq >= ?",
                (hold[0], identity["last_source_seq"]),
            ).fetchone()
            store.require(
                covered and changed is None,
                f"{job}: ownership of the original hold is uncertain",
            )


def _activation(site: Site, job: str, operation: Json, status: Json) -> Json | None:
    row = status["jobs"][job]
    before = operation["before"]
    if row["run_number"] == before["run"]:
        return None
    wanted = before["run"] + 1
    store.require(row["run_number"] == wanted, f"{job}: expected exactly one new run")
    history = ask(site, "history", job=job, limit=1)
    store.require(
        history.get("ok") and history.get("baseline_id") == status["baseline_id"],
        f"{job}: cannot qualify its new run's dispatch",
    )
    available = history["runs"]
    store.require(
        len(available) == 1 and available[0]["row"]["run_number"] == wanted,
        f"{job}: waiting for the intended dispatch to become readable",
    )
    attempts = available[0]["attempts"]
    store.require(
        len(attempts) == 1
        and attempts[0]["ordinal"] == 1
        and attempts[0]["attempt"] != before["attempt"],
        f"{job}: cannot bind one new attempt",
    )
    return {
        "run": wanted,
        "attempt": attempts[0]["attempt"],
        "started_by": row["started_by"],
        "status": row["status"],
    }


def _release_one(
    site: Site, path: Path, result: Json, job: str, cut: Json, last_source_seq: int
) -> None:
    baseline = result["baseline"]
    status = _status(site, baseline)
    operation = result["jobs"][job]
    if "off_hold" not in operation:
        row = status["jobs"][job]
        store.require(
            row["on_hold"] and row["run_number"] == cut["run"],
            f"{job}: hold or baseline run changed before release",
        )
        if row["state_rev"] != cut["rev"]:
            page = ask(
                site,
                "transitions",
                job=job,
                transition="OFF_HOLD",
                cursor=[last_source_seq, 0],
                limit=1,
            )
            store.require(
                page.get("ok")
                and page.get("baseline_id") == baseline
                and page.get("applied_index") == status["applied_index"]
                and not (page["expired"] or page["gaps"] or page["entries"]),
                f"{job}: maintenance hold ownership changed or is uncertain",
            )
        operation["off_hold"] = _event(status, job, "OFF_HOLD")
        store.persist(path, result)
    if "off_hold_index" not in operation:
        off_hold = operation["off_hold"]
        decision = ask(site, "sendevent", **off_hold)
        _applied(decision, off_hold)
        operation["off_hold_index"] = decision["index"]
        store.persist(path, result)
    if not cut["watcher"]:
        operation["done"] = True
        return
    status = _status(site, baseline)
    activation = _activation(site, job, operation, status)
    if activation is None and job in site.force_watchers:
        row = status["jobs"][job]
        store.require(
            row["job_type"] == "FW"
            and not row["on_hold"]
            and not row["on_ice"]
            and not row["on_noexec"]
            and row["status"] not in BUSY
            and not row.get("attempt")
            and not row.get("watching"),
            f"{job}: refreshed row does not qualify for kickoff",
        )
        if "force" not in operation:
            # The atomic precondition comes from the very read that proved this run is idle.
            operation["force"] = _event(status, job, "FORCE_STARTJOB")
            store.persist(path, result)
        event = operation["force"]
        decision = ask(site, "sendevent", **event)
        if decision.get("code") != "precondition_failed":
            _applied(decision, event)
        operation["force_decision"] = {
            key: decision.get(key) for key in ("decision", "code", "index")
        }
        store.persist(path, result)
        activation = _activation(site, job, operation, _status(site, baseline))
        store.require(
            activation is not None, f"{job}: force outcome did not qualify one intended run"
        )
    operation["activation"] = activation
    operation["done"] = True


def release(site: Site) -> Json:
    with (
        store.lock(site.path("service.lock"), fcntl.LOCK_SH),
        store.lock(site.path("actions.lock")),
    ):
        source = _verified(site)
        permit = store.json_file(site.path("permit.json"))
        admission_path, admission = _service_record(site, True)
        verdict = store.digest(site.path("verified.json"))
        store.require(
            permit["target"]
            and permit["basis"] == store.digest(admission_path)
            and admission["verification"] == verdict,
            "admit the verified target before release",
        )
        identity = source["identity"]
        baseline = identity["baseline_id"]
        _status(site, baseline)
        meta = _active_meta(site)
        store.require(
            meta["state_version"] == "30" and meta["root_id"] == identity["root_id"],
            "release requires the verified v30 root",
        )
        hold_path = site.path("holds.json")
        if site.hold_jobs:
            store.require(
                store.digest(hold_path) == source["holds"],
                "maintenance hold evidence changed after sealing",
            )
        plan = store.json_file(hold_path)["jobs"] if site.hold_jobs else {}
        path = site.path("released.json")
        seal = verdict
        if path.exists():
            result = store.json_file(path)
            store.require(
                result["verification"] == seal and result["baseline"] == baseline,
                "release evidence names a different migration",
            )
        else:
            result = {
                "verification": seal,
                "baseline": baseline,
                "jobs": {
                    job: {"before": identity["job_cut"][job]}
                    for job, entry in plan.items()
                    if entry["owned"]
                },
            }
            store.persist(path, result)
        for job, entry in result["jobs"].items():
            if not entry.get("done"):
                _release_one(site, path, result, job, entry["before"], identity["last_source_seq"])
                store.persist(path, result)
        return result
