"""ControlServer + CLI tests (phase 11c).

Normative spec: docs/runner-design.md ss10 (control plane), ss9 (time
domains), ss13 (testing), and runner.py's own 11c docstring block (DL-45
pins the decisions). House style follows test_runner_adapters.py: real
domain (RealClock + FakeAdapter, durations as short real sleeps),
asyncio.run per scenario, tmp_path run roots.

Every expected outcome here was verified empirically against the real
ControlServer/CLI before the assertion was written (CLAUDE.md: fidelity is
tested, not asserted) -- see the final report for anything that surprised us
or contradicted the design doc.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import shlex
import signal
import socket as socket_mod
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest
import typer
from proc_pipes import close_pipes
from typer.testing import CliRunner

from dsl41.cli import app
from dsl41.ir import lower_source
from dsl41.oracle import Oracle
from dsl41.oracle_state import INJECTABLE_STATUSES, Event, EventKind, JobStatus, TraceEntry
from dsl41.runner import Engine
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_admission import PROTOCOL_VERSION, Attempt, addressed_key, apply_attempt
from dsl41.runner_clock import EngineError, RealClock, VirtualClock
from dsl41.runner_control import (
    JOB_EVENT_VERBS,
    STATUSES,
    ControlServer,
    command,
    read_for,
    revision_in,
)
from dsl41.runner_journal import read_journal, replay_inputs
from dsl41.runner_scheduler import Scheduler
from dsl41.runner_startup import resume_run, start_run

if not sys.platform.startswith(("linux", "darwin")):  # pragma: no cover
    pytest.skip("unix-domain control sockets are POSIX-only", allow_module_level=True)

cli_runner = CliRunner()


def wait_for(predicate, timeout_s: float = 5.0, interval_s: float = 0.02):
    """Poll (blocking) until predicate() is truthy; return its value. Loud on
    timeout. For the SEPARATE-PROCESS CLI integration test only -- in-process
    ControlServer tests must use the async helpers below (a blocking socket
    call on the same thread/loop as the server would deadlock it)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError(f"timed out after {timeout_s}s waiting for {predicate}")


def _socket_accepting(path: Path) -> bool:
    """The control socket is ready once a connection succeeds."""
    with socket_mod.socket(socket_mod.AF_UNIX) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            return False
    return True


def _versioned(request: dict) -> dict:
    """Stamp the protocol version unless the caller named one itself -- the
    same rule the shipped clients follow, so a test that DOES name one can
    still exercise the server's refusal (DL-90)."""
    return request if "v" in request else {**request, "v": PROTOCOL_VERSION}


def _sync_control_call(sock_path: Path, request: dict, timeout: float = 5.0) -> dict:
    """Blocking control-socket round trip -- ONLY for the subprocess test,
    where the engine lives in a different process/loop."""
    with socket_mod.socket(socket_mod.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(sock_path))
        conn.sendall(json.dumps(_versioned(request)).encode("utf-8") + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf)


async def _control_call(sock_path: Path, request: dict) -> dict:
    """Async one-shot control-socket round trip for in-process tests (task
    spec: 'Connect with asyncio.open_unix_connection')."""
    reader, writer = await asyncio.open_unix_connection(str(sock_path))
    try:
        writer.write(json.dumps(_versioned(request)).encode("utf-8") + b"\n")
        await writer.drain()
        line = await reader.readline()
        return json.loads(line)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def _read_revision(sock_path: Path, key: str) -> tuple[str, int]:
    """The read half of a read-then-write: the ss6 header this log answers
    with, and the revision the addressed entity is at right now. The rule for
    WHICH query answers a key, and where the revision sits in its answer,
    comes from runner_control -- the tests are a third client of it, not a
    third place that knows it (DL-91)."""
    read = await _control_call(sock_path, read_for(key))
    return str(read.get("baseline_id") or ""), revision_in(read, key)


def _body(response: dict, engine: Engine) -> dict:
    """Split the ss6 read header off an answer, checking it on the way.

    Every answer publishes `baseline_id` and `applied_index` -- so a
    whole-response assertion that spelled them out would repeat the same
    two lines in every test that pins a shape. This says it once, for all
    of them, and the tests below keep asserting exact shapes rather than
    softening to subset checks."""
    assert "epoch" not in response
    header = {key: response.pop(key, None) for key in ("baseline_id", "applied_index")}
    assert header == {
        "baseline_id": engine.baseline_id,
        "applied_index": engine.frontiers.applied_index,
    }
    return response


def _sync_sendevent(sock_path: Path, verb: str, **payload: object) -> dict:
    """The blocking twin of `_sendevent`, for the subprocess test."""
    key = addressed_key(verb, payload)
    read = _sync_control_call(sock_path, read_for(key))
    return _sync_control_call(
        sock_path,
        command(
            verb,
            payload,
            key=key,
            revision=revision_in(read, key),
            baseline_id=str(read.get("baseline_id") or ""),
        ),
    )


async def _sendevent(
    sock_path: Path, verb: str, *, expect: int | None = None, **payload: object
) -> dict:
    """One mutation, composed the way ss0 requires: read the addressed
    entity's revision, then NAME it. `expect=` pins a revision by hand, which
    is what a test of a LOST race needs -- an auto-read can only ever agree
    with itself."""
    key = addressed_key(verb, payload)
    baseline, current = await _read_revision(sock_path, key)
    return await _control_call(
        sock_path,
        command(
            verb,
            payload,
            key=key,
            revision=current if expect is None else expect,
            baseline_id=baseline,
            claimed_actor="tests@localhost",
        ),
    )


async def _wait_for_async(predicate, timeout_s: float = 3.0, interval_s: float = 0.02):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(interval_s)
    raise AssertionError(f"timed out after {timeout_s}s waiting for {predicate}")


async def _serve(
    run_root: Path,
    text: str,
    *,
    adapter: FakeAdapter | None = None,
    scheduler=None,
    spec_texts: dict[str, str] | None = None,
    estate_fingerprint: dict[str, str] | None = None,
) -> tuple[Engine, ControlServer, asyncio.Task]:
    """Shared harness: a real-domain, hold_open engine serving a control
    socket, with run_until_quiescent(datetime.max) as a background task (the
    exact shape `dsl41 run` drives, ss10)."""
    catalog = lower_source(text)
    clock = RealClock()
    adapter = adapter if adapter is not None else FakeAdapter()
    engine = start_run(
        catalog,
        run_root,
        clock=clock,
        adapters={"CMD": adapter, "FW": adapter},
        scheduler=scheduler,
        hold_open=True,
    )
    server = ControlServer(
        engine,
        run_root / "control.sock",
        spec_texts=spec_texts,
        estate_fingerprint=estate_fingerprint,
    )
    await server.start()
    loop_task = asyncio.ensure_future(engine.run_until_quiescent(datetime.max))
    return engine, server, loop_task


async def _serve_virtual_model(
    run_root: Path, text: str
) -> tuple[Engine, ControlServer, asyncio.Task]:
    """Serve model/control behavior with a virtual clock and fake execution only."""
    adapter = FakeAdapter()
    engine = start_run(
        lower_source(text),
        run_root,
        clock=VirtualClock(start=datetime(2026, 1, 1)),
        adapters={"CMD": adapter, "FW": adapter},
    )
    server = ControlServer(engine, run_root / "control.sock")
    await server.start()

    async def pump() -> None:
        while True:
            await engine.run_until_quiescent(datetime.max)
            engine._activity.clear()
            if not engine._queue:
                await engine._activity.wait()

    return engine, server, asyncio.create_task(pump())


async def _teardown(engine: Engine, server: ControlServer, loop_task: asyncio.Task) -> None:
    loop_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await loop_task
    await server.close()
    await engine.shutdown()
    assert engine.journal is not None
    engine.journal.close()


# ------------------------------------------------------------------ 1. sendevent


def test_sendevent_startjob_drives_a_job_to_success(short_root: Path) -> None:
    text = "insert_job: sv_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        adapter = FakeAdapter({("sv_job", 1): (0.05, 0)}, default=None)
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="sv_job")
            assert resp["ok"] is True

            async def succeeded() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "sv_job"})
                return r["ok"] and r["jobs"]["sv_job"]["status"] == "SUCCESS"

            await _wait_for_async(succeeded)
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_sendevent_unknown_job_is_rejected(short_root: Path) -> None:
    text = "insert_job: uk_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="does-not-exist")
            assert resp["ok"] is False
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_set_global_then_a_value_conditioned_job_fires(short_root: Path) -> None:
    text = "insert_job: gflag_job\njob_type: c\ncommand: x\nmachine: m1\ncondition: v(FLAG) = go\n"

    async def scenario() -> None:
        adapter = FakeAdapter(default=(0.05, 0))
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _sendevent(server.path, "SET_GLOBAL", name="FLAG", value="go")
            assert resp["ok"] is True

            async def started() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "gflag_job"})
                return r["jobs"]["gflag_job"]["status"] != "INACTIVE"

            await _wait_for_async(started)
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_change_status_bad_status_rejected_valid_status_updates_the_store(short_root: Path) -> None:
    text = "insert_job: cs_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            bad = await _sendevent(server.path, "CHANGE_STATUS", job="cs_job", status="BOGUS")
            assert bad["ok"] is False

            good = await _sendevent(
                server.path,
                "CHANGE_STATUS",
                job="cs_job",
                status="SUCCESS",
                exit_code=0,
            )
            assert good["ok"] is True

            async def updated() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "cs_job"})
                return r["jobs"]["cs_job"]["status"] == "SUCCESS"

            await _wait_for_async(updated)
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_non_string_job_verb_is_refused_as_unknown_verb_wal_unchanged(short_root: Path) -> None:
    # DL-228: a verb that is not a string (here a JSON array) is unhashable
    # against JOB_EVENT_VERBS, so `_event_for` must guard with isinstance
    # before the membership test rather than let it raise.
    text = "insert_job: nv_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(run_root, text)
        try:
            before = engine.journal.path.read_bytes()
            resp = await _control_call(
                server.path,
                {"cmd": "sendevent", "verb": [], "payload": {"job": "nv_job"}},
            )
            assert resp["ok"] is False
            assert resp["refused"] is True
            assert resp["code"] == "unknown_verb"
            assert "unknown verb" in resp["error"]
            assert engine.journal.path.read_bytes() == before
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_non_string_change_status_status_is_refused_as_unknown_status_wal_unchanged(
    short_root: Path,
) -> None:
    # DL-228: CHANGE_STATUS's `status not in STATUSES` check needs the same
    # isinstance guard; an array status must not raise a TypeError.
    text = "insert_job: cs2_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(run_root, text)
        try:
            before = engine.journal.path.read_bytes()
            resp = await _control_call(
                server.path,
                {
                    "cmd": "sendevent",
                    "verb": "CHANGE_STATUS",
                    "payload": {"job": "cs2_job", "status": []},
                },
            )
            assert resp["ok"] is False
            assert resp["refused"] is True
            assert resp["code"] == "unknown_status"
            assert "unknown status" in resp["error"]
            assert engine.journal.path.read_bytes() == before
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_every_accepted_control_event_is_journaled_with_source_control(short_root: Path) -> None:
    text = "insert_job: jr_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(run_root, text)
        try:
            await _sendevent(server.path, "ON_HOLD", job="jr_job")
            await _sendevent(server.path, "OFF_HOLD", job="jr_job")
            await _sendevent(server.path, "SET_GLOBAL", name="G1", value="v1")

            async def all_seen() -> bool:
                records = read_journal(run_root)
                kinds = [r["kind"] for r in records if r.get("rec") == "input"]
                return "ON_HOLD" in kinds and "OFF_HOLD" in kinds and "SET_GLOBAL" in kinds

            await _wait_for_async(all_seen)
            records = read_journal(run_root)
            control_inputs = [
                r
                for r in records
                if r.get("rec") == "input" and r["kind"] in ("ON_HOLD", "OFF_HOLD", "SET_GLOBAL")
            ]
            assert len(control_inputs) == 3
            assert all(r["source"] == "control" for r in control_inputs)
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_on_hold_off_hold_roundtrip_visible_in_status_flags(short_root: Path) -> None:
    text = "insert_job: hold_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            await _sendevent(server.path, "ON_HOLD", job="hold_job")

            async def held() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "hold_job"})
                return r["jobs"]["hold_job"]["on_hold"] is True

            await _wait_for_async(held)

            await _sendevent(server.path, "OFF_HOLD", job="hold_job")

            async def released() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "hold_job"})
                return r["jobs"]["hold_job"]["on_hold"] is False

            await _wait_for_async(released)
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_sendevent_release_resource_roundtrip_frees_held_units(short_root: Path) -> None:
    """DL-256: the wire RELEASE_RESOURCE reaches the oracle through
    JOB_EVENT_VERBS membership, under the mandatory ss0 expect on the job.
    The holder fails with an omitted FREE and keeps its unit; the release
    applies, moves the holder's revision (its reservations are projected)
    and admits the waiter; it is journaled with source=control."""
    text = (
        "insert_resource: CLOCK\nres_type: R\namount: 1\n\n"
        "insert_job: ch\njob_type: c\ncommand: x\nmachine: m1\nresources: (CLOCK, QUANTITY=1)\n\n"
        "insert_job: cw\njob_type: c\ncommand: y\nmachine: m1\nresources: (CLOCK, QUANTITY=1)\n"
    )

    async def scenario() -> None:
        adapter = FakeAdapter({("ch", 1): (0.0, 1)}, default=None)
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            assert (await _sendevent(server.path, "STARTJOB", job="ch"))["ok"] is True

            async def failed() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "ch"})
                return r["jobs"]["ch"]["status"] == "FAILURE"

            await _wait_for_async(failed)
            assert (await _sendevent(server.path, "STARTJOB", job="cw"))["ok"] is True
            queued = await _control_call(server.path, {"cmd": "status", "job": "cw"})
            assert queued["jobs"]["cw"]["status"] == "QUE_WAIT"
            before = await _control_call(server.path, {"cmd": "status", "job": "ch"})

            applied = await _sendevent(server.path, "RELEASE_RESOURCE", job="ch")
            assert applied["ok"] is True and applied["decision"] == "applied"
            moved = applied["revisions"]["job:ch"]
            assert moved == before["jobs"]["ch"]["state_rev"] + 1
            after = await _control_call(server.path, {"cmd": "status", "job": "cw"})
            assert after["jobs"]["cw"]["status"] == "RUNNING"
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())
    records = read_journal(short_root / "run")
    releases = [
        r for r in records if r.get("rec") == "input" and r.get("kind") == "RELEASE_RESOURCE"
    ]
    assert len(releases) == 1 and releases[0].get("source") == "control"


def test_sendevent_disarm_roundtrip_expect_gated_and_journaled(short_root: Path) -> None:
    """DL-158: the wire DISARM reaches the oracle branch through
    JOB_EVENT_VERBS membership alone -- framing, the mandatory ss0 expect,
    journaling and replay all come from the set. Pinned here: a request
    with NO expect is refused and nothing is journaled; one composed
    against the PRE-ARM revision is admitted and REJECTED (the arm moved
    the revision), applying nothing; the well-composed one applies, drops
    the latch, answers with the moved revision, and sits in the WAL with
    source=control; a second DISARM on the now-unarmed job applies as the
    journaled no-op. The durable audit distinction is the trace reason
    (DL-233), not the decision's revisions map: `sendevent DISARM` for the
    drop, `sendevent DISARM (no latch)` for the no-op."""
    now = RealClock().now()
    far_tick = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
    text = (
        "insert_job: arm_ctl\njob_type: c\ncommand: x\nmachine: m1\n"
        f'date_conditions: 1\ndays_of_week: all\nstart_times: "{far_tick:%H:%M}"\n'
        "condition: s(gate_ctl)\n\n"
        "insert_job: gate_ctl\njob_type: c\ncommand: y\nmachine: m1\n"
    )

    async def scenario() -> None:
        # the wired scheduler's own tick is hours away: the test injects the
        # tick itself, so the run is deterministic
        engine, server, loop_task = await _serve(
            short_root / "run", text, scheduler=Scheduler(lower_source(text), start=now)
        )
        try:
            before = await _control_call(server.path, {"cmd": "status", "job": "arm_ctl"})
            pre_arm_rev = before["jobs"]["arm_ctl"]["state_rev"]
            ticked = await _sendevent(server.path, "STARTJOB", job="arm_ctl")  # false cond: arms
            assert ticked["ok"] is True
            status = await _control_call(server.path, {"cmd": "status", "job": "arm_ctl"})
            assert status["jobs"]["arm_ctl"]["armed"] is True
            armed_rev = status["jobs"]["arm_ctl"]["state_rev"]
            assert armed_rev != pre_arm_rev  # the arm moved the revision

            # no expect at all: refused at the door, nothing admitted
            key = addressed_key("DISARM", {"job": "arm_ctl"})
            bare = command(
                "DISARM",
                {"job": "arm_ctl"},
                key=key,
                revision=0,
                baseline_id=status["baseline_id"],
            )
            del bare["expect"]
            refused = await _control_call(server.path, bare)
            assert refused["ok"] is False and refused.get("refused") is True

            # the pre-arm revision: admitted, rejected by the ss0 gate --
            # the arm moved the revision out from under it -- applies nothing
            stale = await _sendevent(server.path, "DISARM", job="arm_ctl", expect=pre_arm_rev)
            assert stale["ok"] is False and stale["decision"] == "rejected"
            still = await _control_call(server.path, {"cmd": "status", "job": "arm_ctl"})
            assert still["jobs"]["arm_ctl"]["armed"] is True  # the latch survived

            # the well-composed one: applied, latch dropped, revision moved
            applied = await _sendevent(server.path, "DISARM", job="arm_ctl")
            assert applied["ok"] is True and applied["decision"] == "applied"
            assert applied["revisions"] == {"job:arm_ctl": armed_rev + 1}
            after = await _control_call(server.path, {"cmd": "status", "job": "arm_ctl"})
            assert after["jobs"]["arm_ctl"]["armed"] is False
            assert after["jobs"]["arm_ctl"]["status"] == "INACTIVE"  # the drop is the whole effect

            # the no-op on the unarmed job: applied. Its decision's revisions
            # map happens to be empty here, but DL-233 is clear the map is
            # not the discriminator -- the trace reason is
            noop = await _sendevent(server.path, "DISARM", job="arm_ctl")
            assert noop["ok"] is True and noop["decision"] == "applied"
            assert noop["revisions"] == {}

            # DL-233: the trace reason, not the revisions map, tells the
            # drop from the no-op
            trace = await _control_call(server.path, {"cmd": "trace"})
            disarm_causes = [
                e["cause"]
                for e in trace["entries"]
                if e["job"] == "arm_ctl" and e["transition"] == "DISARM"
            ]
            assert disarm_causes == ["sendevent DISARM", "sendevent DISARM (no latch)"]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())

    records = read_journal(short_root / "run")
    disarms = [r for r in records if r.get("rec") == "input" and r.get("kind") == "DISARM"]
    # exactly THREE admitted DISARM inputs: the rejected-by-precondition one
    # (admission is the commit point; its decision is the rejection), the
    # applied drop, and the applied no-op. The no-expect refusal left no
    # record at all.
    assert len(disarms) == 3
    assert all(r.get("source") == "control" for r in disarms)
    # the decision records of the three admitted DISARMs, read from the
    # artifact itself -- rejected/empty, applied/one-moved-revision,
    # applied/empty, in that order. Per DL-233 these revisions are not the
    # audit discriminator (the trace reason is, asserted above); recorded
    # here only as the shape this run happens to produce
    decisions = {r["index"]: r for r in records if r.get("rec") == "decision"}
    verdicts = [
        (decisions[r["seq"]]["decision"], decisions[r["seq"]]["revisions"]) for r in disarms
    ]
    assert verdicts[0][0] == "rejected" and verdicts[0][1] == {}
    assert verdicts[1][0] == "applied" and list(verdicts[1][1]) == ["job:arm_ctl"]
    assert verdicts[2] == ("applied", {})


# ------------------------------------------------------------------- 2. queries


def test_status_query_all_single_and_unknown(short_root: Path) -> None:
    text = (
        "insert_job: st_a\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: st_b\njob_type: c\ncommand: y\nmachine: m1\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            all_resp = await _control_call(server.path, {"cmd": "status"})
            assert all_resp["ok"] is True
            assert set(all_resp["jobs"]) == {"st_a", "st_b"}
            assert all_resp["jobs"]["st_a"]["status"] == "INACTIVE"

            single = await _control_call(server.path, {"cmd": "status", "job": "st_b"})
            assert single["ok"] is True
            assert set(single["jobs"]) == {"st_b"}

            unknown = await _control_call(server.path, {"cmd": "status", "job": "nope"})
            assert unknown["ok"] is False
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_startjob_via_control_socket_tags_cause_and_started_by_control(short_root: Path) -> None:
    """(DL-68): an operator sendevent STARTJOB is distinguishable from a
    scheduler tick -- the trace cause reads "STARTJOB event (control)" and
    the status verb serves it as started_by (null before any start)."""
    text = "insert_job: prov_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            before = await _control_call(server.path, {"cmd": "status", "job": "prov_job"})
            assert before["jobs"]["prov_job"]["started_by"] is None

            await _sendevent(server.path, "STARTJOB", job="prov_job")

            async def done() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "prov_job"})
                return r["jobs"]["prov_job"]["status"] == "SUCCESS"

            await _wait_for_async(done)
            after = await _control_call(server.path, {"cmd": "status", "job": "prov_job"})
            assert after["jobs"]["prov_job"]["started_by"] == "STARTJOB event (control)"
            starting = next(
                t for t in engine.oracle.trace() if t.transition == "INACTIVE->STARTING"
            )
            assert starting.cause == "STARTJOB event (control)"
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_force_startjob_via_control_socket_tags_cause_and_started_by_control(
    short_root: Path,
) -> None:
    """(DL-68): sendevent FORCE_STARTJOB tags exactly like plain STARTJOB --
    "FORCE_STARTJOB event (control)" -- distinguishing the forced bypass
    (SEM-23: the condition below is false and would otherwise arm-and-wait)
    from an ordinary control-socket start in both the trace cause and the
    status verb's started_by."""
    text = (
        "insert_job: force_dep\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: force_job\njob_type: c\ncommand: y\nmachine: m1\n"
        "condition: s(force_dep)\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _sendevent(server.path, "FORCE_STARTJOB", job="force_job")
            assert resp["ok"] is True

            async def done() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "force_job"})
                return r["jobs"]["force_job"]["status"] == "SUCCESS"

            await _wait_for_async(done)
            after = await _control_call(server.path, {"cmd": "status", "job": "force_job"})
            assert after["jobs"]["force_job"]["started_by"] == "FORCE_STARTJOB event (control)"
            starting = next(
                t
                for t in engine.oracle.trace()
                if t.job == "force_job" and t.transition == "INACTIVE->STARTING"
            )
            assert starting.cause == "FORCE_STARTJOB event (control)"
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_trace_query_since_filtering(short_root: Path) -> None:
    text = "insert_job: tr_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        adapter = FakeAdapter({("tr_job", 1): (0.05, 0)}, default=None)
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="tr_job")
            assert resp["ok"] is True

            async def has_three() -> bool:
                r = await _control_call(server.path, {"cmd": "trace"})
                return r["ok"] and len(r["entries"]) >= 3

            await _wait_for_async(has_three)

            full = await _control_call(server.path, {"cmd": "trace"})
            assert full["ok"] is True
            assert len(full["entries"]) == full["last_seq"]
            assert [e["seq"] for e in full["entries"]] == list(range(1, full["last_seq"] + 1))
            # DL-537: the entry that begins the run adds its number
            base = {"seq", "at", "job", "transition", "cause"}
            assert [set(e) for e in full["entries"]] == [
                base | {"run_number"},
                *[base] * (len(full["entries"]) - 1),
            ]
            assert full["entries"][0]["run_number"] == 1

            partial = await _control_call(server.path, {"cmd": "trace", "since": 1})
            assert [e["seq"] for e in partial["entries"]] == list(range(2, full["last_seq"] + 1))
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


@pytest.mark.parametrize("at", ["2026-11-11T04:00:00+00:00", "2026-11-11T04:00:00+05:30"])
@pytest.mark.parametrize(
    "facts",
    [
        {},
        {"start_source": "scheduler"},
        {"run_number": 0},
        {"refused_status": "QUE_WAIT"},
        {"start_source": "scheduler", "run_number": 1, "refused_status": "RUNNING"},
    ],
)
def test_trace_answer_preserves_legacy_bytes_and_adds_only_set_facts(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, at: str, facts: dict
) -> None:
    async def scenario() -> None:
        engine, server, loop_task = await _serve(
            short_root / "run", "insert_job: origin\njob_type: c\ncommand: x\nmachine: m1\n"
        )
        try:
            entry = TraceEntry(
                at=datetime.fromisoformat(at),
                job="origin",
                transition="START_REFUSED",
                cause="opaque",
                **facts,
            )
            monkeypatch.setattr(engine.oracle, "trace_since", lambda since: (1, [entry]))
            answer = await _control_call(server.path, {"cmd": "trace"})
            [actual] = answer["entries"]
            expected = {
                "seq": 1,
                "at": at,
                "job": "origin",
                "transition": "START_REFUSED",
                "cause": "opaque",
                **facts,
            }
            assert actual["at"].encode() == at.encode()
            assert json.dumps(actual).encode() == json.dumps(expected, sort_keys=True).encode()
            built = server._trace({"since": 0})["entries"][0]
            assert list(built) == ["seq", "at", "job", "transition", "cause", *facts]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_trace_answer_includes_refusal_facts_only_when_set(short_root: Path) -> None:
    async def scenario() -> None:
        adapter = FakeAdapter(default=None)
        engine, server, loop_task = await _serve(
            short_root / "run",
            "insert_job: origin\njob_type: c\ncommand: x\nmachine: m1\n",
            adapter=adapter,
        )
        try:
            assert (await _sendevent(server.path, "STARTJOB", job="origin"))["ok"]
            assert (await _sendevent(server.path, "STARTJOB", job="origin"))["ok"]
            answer = await _control_call(server.path, {"cmd": "trace"})
            [refused] = [e for e in answer["entries"] if e["transition"] == "START_REFUSED"]
            assert refused["start_source"] == "control"
            assert refused["run_number"] == 1
            assert refused["refused_status"] in ("STARTING", "RUNNING")
            assert set(refused) == {
                "seq",
                "at",
                "job",
                "transition",
                "cause",
                "start_source",
                "run_number",
                "refused_status",
            }
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


#: The `explain` answer's fields before DL-534, and an atom's.
_EXPLAIN_LEGACY = ("ok", "job", "condition", "satisfied", "atoms")
_ATOM_LEGACY = ("atom", "true", "actual")


def _legacy_atoms(answer: dict) -> list[dict]:
    return [{k: atom[k] for k in _ATOM_LEGACY if k in atom} for atom in answer["atoms"]]


def test_explain_null_condition_and_status_atom_truth_before_and_after(short_root: Path) -> None:
    text = (
        "insert_job: ex_a\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: ex_b\njob_type: c\ncommand: y\nmachine: m1\ncondition: s(ex_a)\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            none_resp = _body(
                await _control_call(server.path, {"cmd": "explain", "job": "ex_a"}), engine
            )
            # the legacy fields stay as they were; DL-534's are additive
            assert {key: none_resp.pop(key) for key in _EXPLAIN_LEGACY} == {
                "ok": True,
                "job": "ex_a",
                "condition": None,
                "satisfied": True,
                "atoms": [],
            }
            assert sorted(none_resp) == ["as_of", "attempt", "disposition", "gates", "wake"]

            before = await _control_call(server.path, {"cmd": "explain", "job": "ex_b"})
            assert before["ok"] is True
            assert before["condition"] == "s(ex_a)"
            assert before["satisfied"] is False
            assert _legacy_atoms(before) == [{"atom": "s(ex_a)", "true": False}]

            resp = await _sendevent(server.path, "CHANGE_STATUS", job="ex_a", status="SUCCESS")
            assert resp["ok"] is True

            async def satisfied() -> bool:
                r = await _control_call(server.path, {"cmd": "explain", "job": "ex_b"})
                return bool(r["satisfied"])

            await _wait_for_async(satisfied)
            after = await _control_call(server.path, {"cmd": "explain", "job": "ex_b"})
            assert after["satisfied"] is True
            assert _legacy_atoms(after) == [{"atom": "s(ex_a)", "true": True}]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_plan_waves_for_a_chain_and_a_cycle_refuses(short_root: Path) -> None:
    chain_text = (
        "insert_job: pl_a\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: pl_b\njob_type: c\ncommand: y\nmachine: m1\ncondition: s(pl_a)\n\n"
        "insert_job: pl_c\njob_type: c\ncommand: z\nmachine: m1\ncondition: s(pl_b)\n"
    )
    cycle_text = (
        "insert_job: cy_a\njob_type: c\ncommand: x\nmachine: m1\ncondition: s(cy_b)\n\n"
        "insert_job: cy_b\njob_type: c\ncommand: y\nmachine: m1\ncondition: s(cy_a)\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run_chain", chain_text)
        try:
            resp = await _control_call(server.path, {"cmd": "plan"})
            assert _body(resp, engine) == {"ok": True, "waves": [["pl_a"], ["pl_b"], ["pl_c"]]}
        finally:
            await _teardown(engine, server, loop_task)

        engine2, server2, loop_task2 = await _serve(short_root / "run_cycle", cycle_text)
        try:
            resp2 = await _control_call(server2.path, {"cmd": "plan"})
            assert resp2["ok"] is False and resp2["code"] == "plan_cycle"
        finally:
            await _teardown(engine2, server2, loop_task2)

    asyncio.run(scenario())


def test_spec_serves_the_rendered_block_and_nulls_without_texts(short_root: Path) -> None:
    """DL-64 `spec` verb: the job's preserve-rendered JIL block when the
    server was given spec texts (the `dsl41 run` path renders them from the
    post-placeholder AST), jil:null when it was not (embedders), and the
    usual unknown-job refusal."""
    text = (
        "insert_job: sp_box\njob_type: b\n\n"
        "insert_job: sp_a\njob_type: c\ncommand: echo hi\nmachine: m1\nbox_name: sp_box\n"
    )
    block = "insert_job: sp_a\njob_type: c\ncommand: echo hi\nmachine: m1\nbox_name: sp_box\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(
            short_root / "run", text, spec_texts={"sp_a": block}
        )
        try:
            resp = await _control_call(server.path, {"cmd": "spec", "job": "sp_a"})
            assert _body(resp, engine) == {
                "ok": True,
                "job": "sp_a",
                "job_type": "CMD",
                "box_name": "sp_box",
                "jil": block,
            }
            resp = await _control_call(server.path, {"cmd": "spec", "job": "sp_box"})
            assert resp["ok"] is True and resp["jil"] is None  # no text handed over
            resp = await _control_call(server.path, {"cmd": "spec", "job": "nope"})
            assert resp["ok"] is False
        finally:
            await _teardown(engine, server, loop_task)

        engine2, server2, loop_task2 = await _serve(short_root / "run_bare", text)
        try:
            resp = await _control_call(server2.path, {"cmd": "spec", "job": "sp_a"})
            assert resp["ok"] is True and resp["jil"] is None
        finally:
            await _teardown(engine2, server2, loop_task2)

    asyncio.run(scenario())


def test_spec_texts_helper_renders_post_placeholder_blocks() -> None:
    """The `dsl41 run` side of DL-64: _spec_texts maps every catalog job to
    its preserve-rendered statement block -- placeholder-resolved, comments
    kept, separating blank lines dropped."""
    from dsl41.ast_jil import parse
    from dsl41.cli_run import _spec_texts
    from dsl41.ir import lower_catalog
    from dsl41.placeholders import substitute

    source = (
        "/* the box */\n"
        "insert_job: st_box\njob_type: b\n\n\n"
        "insert_job: st_a\njob_type: c\n"
        "command: fakework ~{$WHO}~\nmachine: m1\nbox_name: st_box\n"
    )
    resolved, _ = substitute(source, {"WHO": "st_a"}, file="mem.jil")
    parsed = [parse(resolved, file="mem.jil")]
    catalog = lower_catalog(parsed, permit_unknown=False)
    texts = _spec_texts(parsed, catalog)
    assert set(texts) == {"st_box", "st_a"}
    assert texts["st_box"] == "/* the box */\ninsert_job: st_box\njob_type: b\n"
    assert texts["st_a"] == (
        "insert_job: st_a\njob_type: c\ncommand: fakework st_a\nmachine: m1\nbox_name: st_box\n"
    )


# ------------------------------------------------------------------ 3. subscribe


@pytest.mark.parametrize("during", ["ack", "backfill"])
def test_a_record_appended_while_the_ack_or_the_backfill_is_in_flight_crosses_the_seam_once(
    short_root: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    """control-protocol ss5: the seam is the journal's last seq, read as the feed joins the
    fan-out and before any await. A record appended while the ack is being sent, or while the
    backfill is being read, is above the seam: the live feed carries it and the backfill does
    not, so the subscriber sees it exactly once."""
    from dsl41 import runner_control
    from dsl41.runner_control import ControlServer
    from dsl41.runner_preflight import PreflightItem

    text = "insert_job: sub_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"
    marker = PreflightItem(severity="WARN", code="seam", job="sub_job", message="mid-flight")
    engines: list[Engine] = []

    def append_marker() -> None:
        (engine,) = engines
        assert engine.journal is not None
        engine.journal.preflight([marker], engine.clock.now())

    real_send, real_backfill = ControlServer._send, runner_control.read_backfill

    async def send(server: ControlServer, writer: asyncio.StreamWriter, record: dict) -> None:
        if during == "ack" and record.get("subscribed") is True:
            append_marker()
        await real_send(server, writer, record)

    def backfill(*args: object, **kwargs: object) -> object:
        if during == "backfill":
            append_marker()
        return real_backfill(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ControlServer, "_send", send)
    monkeypatch.setattr(runner_control, "read_backfill", backfill)

    async def scenario() -> list[dict]:
        engine, server, loop_task = await _serve(run_root, text)
        engines.append(engine)
        try:
            assert (await _sendevent(server.path, "ON_HOLD", job="sub_job"))["ok"] is True
            reader, writer = await asyncio.open_unix_connection(str(server.path))
            try:
                writer.write(
                    json.dumps(_versioned({"cmd": "subscribe", "since": 0})).encode() + b"\n"
                )
                await writer.drain()
                lines = [json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))]
                # a live input after the marker: once it arrives, everything before it has
                assert (await _sendevent(server.path, "OFF_HOLD", job="sub_job"))["ok"] is True
                while lines[-1].get("kind") != "OFF_HOLD":
                    lines.append(json.loads(await asyncio.wait_for(reader.readline(), 2.0)))
                return lines
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        finally:
            await _teardown(engine, server, loop_task)

    lines = asyncio.run(scenario())
    marked = [r for r in lines if r.get("rec") == "preflight" and r["items"][0]["code"] == "seam"]
    assert len(marked) == 1
    held = [r for r in lines if r.get("kind") == "ON_HOLD"]
    assert len(held) == 1  # the backfill still carried what preceded the seam
    assert lines.index(held[0]) < lines.index(marked[0])


def test_subscribe_backfills_since_zero_then_streams_a_live_record_once(short_root: Path) -> None:
    text = "insert_job: sub_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(run_root, text)
        try:
            r1 = await _sendevent(server.path, "ON_HOLD", job="sub_job")
            assert r1["ok"] is True

            async def journaled() -> bool:
                records = read_journal(run_root)
                return any(r.get("kind") == "ON_HOLD" for r in records)

            await _wait_for_async(journaled)

            reader, writer = await asyncio.open_unix_connection(str(server.path))
            try:
                writer.write(
                    json.dumps(_versioned({"cmd": "subscribe", "since": 0})).encode() + b"\n"
                )
                await writer.drain()
                ack = json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
                assert ack == {"ok": True, "subscribed": True, "since": 0}

                backfilled = []
                seen_opening = False
                while True:
                    line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                    record = json.loads(line)
                    backfilled.append(record)
                    if record.get("rec") == "segment":
                        seen_opening = True
                    if record.get("kind") == "ON_HOLD":
                        break
                assert seen_opening
                assert sum(1 for r in backfilled if r.get("kind") == "ON_HOLD") == 1

                # a NEW live event, sent only after the backfill is fully drained
                r2 = await _sendevent(server.path, "OFF_HOLD", job="sub_job")
                assert r2["ok"] is True
                # every admitted input is now followed by its ss4 result
                # record, which streams like any other record -- drain past
                # the trailing ones to reach the new input
                live: dict[str, object] = {}
                while live.get("kind") is None:
                    live = json.loads(await asyncio.wait_for(reader.readline(), timeout=2.0))
                assert live.get("kind") == "OFF_HOLD"
                # the seq'd input record must not have been duplicated across
                # the backfill/live seam
                assert sum(1 for r in backfilled if r.get("kind") == "OFF_HOLD") == 0
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


# ------------------------------------------------------------- 4. socket hygiene


def test_control_socket_file_mode_is_0600(short_root: Path) -> None:
    text = "insert_job: perm_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            mode = server.path.stat().st_mode & 0o777
            assert mode == 0o600
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_stale_socket_file_is_detected_and_claimed(short_root: Path) -> None:
    text = "insert_job: stale_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        run_root.mkdir()
        sock_path = run_root / "control.sock"
        dead = socket_mod.socket(socket_mod.AF_UNIX)
        dead.bind(str(sock_path))
        dead.close()  # nothing listening: a crashed run's leftover
        assert sock_path.exists()

        catalog = lower_source(text)
        engine = start_run(catalog, run_root, clock=RealClock(), adapters={"CMD": FakeAdapter()})
        server = ControlServer(engine, sock_path)
        await server.start()  # must claim it silently, never raise
        try:
            assert sock_path.exists()
            assert (sock_path.stat().st_mode & 0o777) == 0o600
        finally:
            await server.close()
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()

    asyncio.run(scenario())


def test_live_socket_refuses_a_second_engine(short_root: Path) -> None:
    text = "insert_job: live_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            second = ControlServer(engine, server.path)
            with pytest.raises(EngineError, match="live"):
                await second.start()
            # the refused probe left a half-accepted connection on the live
            # server; a real round-trip both proves the server survived the
            # probe AND drains that connection through its handler before
            # teardown (unix accepts process in order) -- without it the
            # probe's transport can still be mid-accept when the server
            # closes, and its GC trips after the loop is gone
            response = await _control_call(server.path, {"cmd": "status"})
            assert response["ok"] is True
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


# ------------------------------------------------- 5. commit-discipline regression


def test_fast_real_completion_processed_before_a_far_later_term_run_time_timer() -> None:
    """DL-45 decision 1 regression, two engine bugs in one net.
    A job held RUNNING by an inert adapter arms a term_run_time timer 60s in
    the future; a second, scripted job completes after ~0.1s of real time.
    The pre-11c engine journaled the advance and slept UNINTERRUPTIBLY until
    the timer's instant, so the fast completion (stamped mid-sleep) fed
    BEHIND the already-advanced oracle clock and crashed with OracleError
    "feed time went backwards". The first 11c cut then had the T2 shortcut:
    with the only KNOWN due instant beyond the horizon it returned in
    microseconds, abandoning the live adapter whose completion had no due
    timestamp. The fixed engine processes the completion promptly, waits
    out the horizon for the still-live job, and returns at the horizon --
    fast is SUCCESS, no crash, ~2s wall time."""
    text = (
        "insert_job: parked\njob_type: c\ncommand: x\nmachine: m1\nterm_run_time: 1\n\n"
        "insert_job: fast\njob_type: c\ncommand: y\nmachine: m1\n"
    )

    async def scenario() -> float:
        clock = RealClock()
        adapter = FakeAdapter({("fast", 1): (0.1, 0)}, default=None)
        engine = Engine(lower_source(text), clock=clock, adapters={"CMD": adapter, "FW": adapter})
        now = clock.now()
        engine.inject(Event(at=now, kind="STARTJOB", payload={"job": "parked"}))
        engine.inject(Event(at=now, kind="STARTJOB", payload={"job": "fast"}))
        t0 = time.monotonic()
        await engine.run_until_quiescent(now + timedelta(seconds=2))
        elapsed = time.monotonic() - t0
        assert engine.oracle.store.job["fast"].status == "SUCCESS"
        await engine.shutdown()
        return elapsed

    elapsed = asyncio.run(scenario())
    assert elapsed < 5.0


# ------------------------------------------------------------------------ 6. CLI


def test_cli_rehearse_scheduled_estate_deterministic_start_hours(tmp_path: Path) -> None:
    jil = tmp_path / "estate.jil"
    jil.write_text(
        "insert_job: reh_job\njob_type: c\ncommand: x\nmachine: m1\n"
        'date_conditions: 1\ndays_of_week: all\nstart_times: "08:00"\n',
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app, ["rehearse", str(jil), "--start", "2026-07-06T08:00:00", "--hours", "1"]
    )
    assert result.exit_code == 0, result.output
    assert "reh_job" in result.output
    assert "SUCCESS" in result.output


def test_cli_rehearse_timezone_map_resolves_a_city_name(tmp_path: Path) -> None:
    """(SEM-35/DL-62): --timezone-map feeds the instance's autotimezone
    listing in; `timezone: Zurich` schedules at Zurich-local time (09:00
    CEST = 07:00 UTC) and the run completes without the city-default WARN."""
    jil = tmp_path / "estate.jil"
    jil.write_text(
        "insert_job: zrh_job\njob_type: c\ncommand: x\nmachine: m1\n"
        'date_conditions: 1\ndays_of_week: all\nstart_times: "09:00"\ntimezone: Zurich\n',
        encoding="utf-8",
    )
    tz_map = tmp_path / "ujo_timezones.txt"
    tz_map.write_text(
        "Entry Type Zone\n------ ---- ----\nZurich City Europe/Zurich\n", encoding="utf-8"
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--timezone-map",
            str(tz_map),
            "--start",
            "2026-07-06T00:00:00",
            "--hours",
            "8",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "zrh_job" in result.output
    assert "SUCCESS" in result.output
    assert "WARN" not in result.output  # mapped, not assumed


def test_cli_rehearse_malformed_timezone_map_exits_2(tmp_path: Path) -> None:
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: j\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    tz_map = tmp_path / "bad_map.txt"
    tz_map.write_text("utterly not a listing at all\n", encoding="utf-8")
    result = cli_runner.invoke(app, ["rehearse", str(jil), "--timezone-map", str(tz_map)])
    assert result.exit_code == 2
    assert "--timezone-map" in result.output


def test_cli_rehearse_with_a_scenario_file(tmp_path: Path) -> None:
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: sc_job\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "adapter": {
                    "default": None,
                    "runs": [{"job": "sc_job", "run_number": 1, "duration_s": 0.0, "exit_code": 0}],
                },
                "events": [
                    {"at": "2026-07-06T08:00:00", "kind": "STARTJOB", "payload": {"job": "sc_job"}}
                ],
            }
        ),
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--scenario",
            str(scenario),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "sc_job" in result.output
    assert "SUCCESS" in result.output


@pytest.mark.parametrize(
    ("at", "fires"),
    [
        ("2026-07-06T09:00:00Z", "2026-07-06T09:00:00"),
        ("2026-07-06T10:00:00+02:00", "2026-07-06T08:00:00"),
        ("2026-07-06T09:00:00", "2026-07-06T09:00:00"),
    ],
    ids=["Z", "offset", "no-zone"],
)
def test_cli_rehearse_scenario_event_at_reads_as_start_does(
    tmp_path: Path, at: str, fires: str
) -> None:
    """DL-44 (5), DL-178 (j), DL-179 (e): an event's `at` takes a zone and is read as UTC without
    one, the rule --start follows; the engine only sees naive UTC."""
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: tz_job\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps({"events": [{"at": at, "kind": "STARTJOB", "payload": {"job": "tz_job"}}]}),
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--scenario",
            str(scenario),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "3",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    trace = json.loads(result.output)["trace"]
    starts = [
        t["at"] for t in trace if t["job"] == "tz_job" and t["transition"].endswith("->STARTING")
    ]
    assert starts == [fires]


def test_cli_rehearse_scenario_aware_event_at_under_the_flag_sweep(tmp_path: Path) -> None:
    """The --sweep flags path compares each SET_GLOBAL `at` with the start (DL-44 (5), DL-179 (e))."""
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: tz_job\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    payload = {"name": "g", "value": "1"}
    event = {"at": "2026-07-06T10:00:00+02:00", "kind": "SET_GLOBAL", "payload": payload}
    scenario.write_text(json.dumps({"events": [event]}), encoding="utf-8")
    result = cli_runner.invoke(
        app,
        ["rehearse", str(jil), "--scenario", str(scenario), "--start", "2026-07-06T08:00:00"]
        + ["--hours", "3", "--check-cadence", "--sweep", "flags"],
    )
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert "tz_job" in result.output


def test_cli_rehearse_scenario_object_default_and_summary(tmp_path: Path) -> None:
    """DL-180 (4)+(5): `adapter.default` in the runs-entry object form used
    to die as a leaked KeyError(0); --summary appends per-job run counts,
    never-started catalog jobs included with runs=0."""
    jil = tmp_path / "estate.jil"
    jil.write_text(
        "insert_job: twice_job\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: idle_job\njob_type: c\ncommand: x\nmachine: m1\n",
        encoding="utf-8",
    )
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "adapter": {"default": {"duration_s": 0.0, "exit_code": 0}},
                "events": [
                    {
                        "at": "2026-07-06T08:00:00",
                        "kind": "STARTJOB",
                        "payload": {"job": "twice_job"},
                    },
                    {
                        "at": "2026-07-06T09:00:00",
                        "kind": "STARTJOB",
                        "payload": {"job": "twice_job"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--scenario",
            str(scenario),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "2",
            "--format",
            "summary",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "twice_job runs=2 final=SUCCESS" in result.output
    assert "idle_job runs=0 final=-" in result.output


def test_cli_rehearse_scenario_park_per_job_and_per_run(tmp_path: Path) -> None:
    """DL-180 (3): `park` parks every run of the named jobs -- the file
    watcher that must not fire -- and a runs entry with park:true parks one
    run while the default still completes the rest."""
    jil = tmp_path / "estate.jil"
    jil.write_text(
        "insert_job: watcher\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: worker\njob_type: c\ncommand: x\nmachine: m1\n",
        encoding="utf-8",
    )
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "adapter": {
                    "park": ["watcher"],
                    "runs": [{"job": "worker", "run_number": 2, "park": True}],
                },
                "events": [
                    {
                        "at": "2026-07-06T08:00:00",
                        "kind": "STARTJOB",
                        "payload": {"job": "watcher"},
                    },
                    {"at": "2026-07-06T08:00:00", "kind": "STARTJOB", "payload": {"job": "worker"}},
                    {"at": "2026-07-06T09:00:00", "kind": "STARTJOB", "payload": {"job": "worker"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--scenario",
            str(scenario),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "2",
            "--format",
            "summary",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "watcher runs=1 final=RUNNING" in result.output  # parked, never completes
    assert "worker runs=2 final=RUNNING" in result.output  # run 1 done, run 2 parked


def test_cli_rehearse_scenario_bad_default_shape_names_both_forms(tmp_path: Path) -> None:
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: j\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"adapter": {"default": {"duration": 1}}}), encoding="utf-8")
    result = cli_runner.invoke(app, ["rehearse", str(jil), "--scenario", str(scenario)])
    assert result.exit_code == 2
    assert "adapter.default" in result.output
    assert "duration_s" in result.output


def test_cli_rehearse_format_json_carries_trace_and_per_job_summary(tmp_path: Path) -> None:
    jil = tmp_path / "estate.jil"
    jil.write_text("insert_job: js_job\njob_type: c\ncommand: x\nmachine: m1\n", encoding="utf-8")
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        json.dumps(
            {
                "events": [
                    {"at": "2026-07-06T08:00:00", "kind": "STARTJOB", "payload": {"job": "js_job"}}
                ]
            }
        ),
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--scenario",
            str(scenario),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "1",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["jobs"]["js_job"] == {"runs": 1, "final_status": "SUCCESS"}
    assert any(t["transition"].endswith("->STARTING") for t in doc["trace"])
    # typer owns the enum refusal; its usage box is styled and
    # width-wrapped per environment (the v1.2.0 release build failed on a
    # string match against it), so the exit code is the whole assertion
    bogus = cli_runner.invoke(app, ["rehearse", str(jil), "--format", "yaml"])
    assert bogus.exit_code == 2


def test_cli_rehearse_format_json_keeps_stdout_one_document_under_warns(tmp_path: Path) -> None:
    """DL-180 review B1: preflight WARN used to print to stdout AHEAD of the
    JSON document, so any warn-carrying estate broke `| jq`. Under --format
    json the WARN lines go to stderr; stdout parses whole."""
    jil = tmp_path / "estate.jil"
    jil.write_text(
        "insert_job: warned_job\njob_type: c\ncommand: x\nmachine: m1\ngroup: batch\n",
        encoding="utf-8",
    )
    result = cli_runner.invoke(
        app,
        [
            "rehearse",
            str(jil),
            "--start",
            "2026-07-06T08:00:00",
            "--hours",
            "1",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)
    assert doc["jobs"]["warned_job"] == {"runs": 0, "final_status": None}
    assert "preflight WARN" in result.stderr
    # text mode is unchanged: the same estate keeps its WARN on stdout
    text = cli_runner.invoke(
        app, ["rehearse", str(jil), "--start", "2026-07-06T08:00:00", "--hours", "1"]
    )
    assert text.exit_code == 0, text.output
    assert "preflight WARN" in text.stdout


def test_cli_rehearse_preflight_error_estate_exits_2(tmp_path: Path) -> None:
    jil = tmp_path / "bad.jil"
    jil.write_text(
        "insert_job: cal_job\njob_type: c\ncommand: x\nmachine: m1\n"
        "date_conditions: 1\nrun_calendar: some_cal\n",
        encoding="utf-8",
    )
    result = cli_runner.invoke(app, ["rehearse", str(jil)])
    assert result.exit_code == 2
    assert "calendar" in result.output


def _query_cli(sock_path: Path, *args: str) -> subprocess.CompletedProcess:
    """One `dsl41 query ...` CLI invocation as a real subprocess, against a
    live control socket (the DL-65 is-success/is-failed predicates need the
    wire; CliRunner has no engine to talk to)."""
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from dsl41.cli import app; app()",
            "query",
            *args,
            "--socket",
            str(sock_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_cli_run_subprocess_sendevent_and_query_end_to_end(short_root: Path, cli_env) -> None:
    """Integration test: spawn `dsl41 run` as a real subprocess (the pattern
    tests/test_runner_lifecycle.py uses), wait for its control socket, drive
    it with sendevent/query over the wire, then stop it with SIGTERM.
    DL-65 rides the same live window: the is-success/is-failed scriptable
    predicates are exercised on both branches (exit 0 on match, 1 on
    mismatch, current status on stdout either way)."""
    jil = short_root / "estate.jil"
    jil.write_text("insert_job: proc_job\njob_type: c\ncommand: exit 0\n", encoding="utf-8")
    run_root = short_root / "run"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from dsl41.cli import app; app()",
            "run",
            str(jil),
            "--run-root",
            str(run_root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        sock_path = run_root / "control.sock"
        wait_for(lambda: _socket_accepting(sock_path), timeout_s=5.0)

        resp = wait_for(
            lambda: _sync_sendevent(sock_path, "STARTJOB", job="proc_job"),
            timeout_s=5.0,
        )
        assert resp["ok"] is True

        def succeeded() -> bool:
            r = _sync_control_call(sock_path, {"cmd": "status", "job": "proc_job"})
            return bool(r["ok"]) and r["jobs"]["proc_job"]["status"] == "SUCCESS"

        wait_for(succeeded, timeout_s=5.0)

        # the `dsl41 run` path hands the server real spec texts (DL-64):
        # the block served over the wire is the loaded source, byte-faithful
        spec = _sync_control_call(sock_path, {"cmd": "spec", "job": "proc_job"})
        assert spec["ok"] is True
        assert spec["jil"] == "insert_job: proc_job\njob_type: c\ncommand: exit 0\n"

        for arguments in (
            ("is-success", "--job", "NOPE"),
            ("status", "NOPE"),
            ("status", "NOPE", "--brief"),
        ):
            unknown = _query_cli(sock_path, *arguments)
            assert unknown.returncode == 2, unknown.stderr
            assert "unknown job 'NOPE'" in unknown.stderr
        unknown_json = _query_cli(sock_path, "status", "NOPE", "--json")
        assert unknown_json.returncode == 2, unknown_json.stderr
        assert json.loads(unknown_json.stdout)["code"] == "unknown_job"

        # DL-65 predicates against the SUCCESS job: is-success matches
        # (exit 0), is-failed does not (exit 1) -- both print the status
        matched = _query_cli(sock_path, "is-success", "--job", "proc_job")
        assert matched.returncode == 0, matched.stderr
        assert matched.stdout.strip() == "SUCCESS"
        mismatched = _query_cli(sock_path, "is-failed", "--job", "proc_job")
        assert mismatched.returncode == 1, mismatched.stderr
        assert mismatched.stdout.strip() == "SUCCESS"

        # flip the job to FAILURE over the wire; the predicates swap branches
        flip = _sync_sendevent(sock_path, "CHANGE_STATUS", job="proc_job", status="FAILURE")
        assert flip["ok"] is True

        def failed() -> bool:
            r = _sync_control_call(sock_path, {"cmd": "status", "job": "proc_job"})
            return bool(r["ok"]) and r["jobs"]["proc_job"]["status"] == "FAILURE"

        wait_for(failed, timeout_s=5.0)
        now_failed = _query_cli(sock_path, "is-failed", "--job", "proc_job")
        assert now_failed.returncode == 0, now_failed.stderr
        assert now_failed.stdout.strip() == "FAILURE"
        not_success = _query_cli(sock_path, "is-success", "--job", "proc_job")
        assert not_success.returncode == 1, not_success.stderr
        assert not_success.stdout.strip() == "FAILURE"

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5.0)
        assert proc.returncode == 0
        assert (run_root / "engine.db").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        close_pipes(proc)


def test_cli_job_calls_its_engine_through_socket_environment(
    short_root: Path, cli_env: None
) -> None:
    """A job reaches its engine without a socket flag, before and after restart (DL-459)."""
    root = short_root.resolve()
    script = root / "job.py"
    script.write_text(
        "import json, os, subprocess, sys\n"
        "def cli(*args):\n"
        "    result = subprocess.run([sys.executable, '-m', 'dsl41', *args],\n"
        "                            capture_output=True, text=True, timeout=15)\n"
        "    assert result.returncode == 0, result.stderr\n"
        "    return json.loads(result.stdout)\n"
        "print(json.dumps({\n"
        "    'socket': os.environ['DSL41_SOCKET'],\n"
        "    'status': cli('query', 'status', '--json'),\n"
        "    'set': cli('sendevent', 'SET_GLOBAL', '--global',\n"
        "               'SOCKET_PROBE=' + os.environ['DSL41_RUN_NUMBER'])\n"
        "}))\n"
    )
    jil = root / "estate.jil"
    jil.write_text(
        "insert_job: socket_job\njob_type: c\ncommand: "
        + shlex.join([sys.executable, str(script)])
        + "\n"
    )
    sock = root / "run" / "control.sock"
    child_env = {**os.environ, "DSL41_SOCKET": str(root / "wrong.sock")}
    for run_number in (1, 2):
        log = root / f"engine-{run_number}.log"
        args = [sys.executable, "-m", "dsl41", "run", "estate.jil", "--run-root", "run"]
        if run_number == 2:
            args.append("--resume")
        with log.open("w") as stream:
            proc = subprocess.Popen(
                args, cwd=root, env=child_env, stdout=stream, stderr=subprocess.STDOUT
            )
            try:

                def ready() -> bool:
                    assert proc.poll() is None, log.read_text()
                    return "engine up; control socket:" in log.read_text()

                wait_for(ready, timeout_s=20)
                assert _sync_sendevent(sock, "STARTJOB", job="socket_job")["ok"] is True

                def succeeded():
                    assert proc.poll() is None, log.read_text()
                    status = _sync_control_call(sock, {"cmd": "status", "job": "socket_job"})
                    row = status["jobs"]["socket_job"]
                    return (
                        status
                        if row["run_number"] == run_number and row["status"] == "SUCCESS"
                        else None
                    )

                status = wait_for(succeeded, timeout_s=30)
                report = json.loads(Path(status["jobs"]["socket_job"]["log_out"]).read_text())
                assert report["socket"] == str(sock)
                assert Path(report["socket"]).is_absolute()
                assert report["status"]["ok"] is True
                assert report["status"]["baseline_id"] == status["baseline_id"]
                assert report["status"]["jobs"]["socket_job"]["run_number"] == run_number
                answer = _sync_control_call(sock, {"cmd": "global", "name": "SOCKET_PROBE"})
                assert answer["globals"]["SOCKET_PROBE"]["value"] == str(run_number)
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=20)
                assert proc.returncode == 0, log.read_text()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)


def _off_hold_all_cli(sock_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from dsl41.cli import app; app()",
            "off-hold-all",
            *args,
            "--socket",
            str(sock_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_cli_off_hold_all_sweeps_every_held_job(short_root: Path) -> None:
    """DL-180 (2): the estate-wide OFF_HOLD. One status read, then one
    ordinary per-job envelope per held job -- the unheld job is untouched,
    --dry-run only lists, and the empty sweep says so and exits 0."""
    jil = short_root / "estate.jil"
    jil.write_text(
        "insert_job: held_box\njob_type: b\n\n"
        "insert_job: held_one\njob_type: c\nbox_name: held_box\ncommand: exit 0\n\n"
        "insert_job: held_two\njob_type: c\nbox_name: held_box\ncommand: exit 0\n"
        "condition: s(held_one)\n\n"
        "insert_job: free_job\njob_type: c\ncommand: exit 0\n",
        encoding="utf-8",
    )
    run_root = short_root / "run"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from dsl41.cli import app; app()",
            "run",
            str(jil),
            "--run-root",
            str(run_root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        sock_path = run_root / "control.sock"
        wait_for(lambda: _socket_accepting(sock_path), timeout_s=5.0)
        jobs = ("held_box", "held_one", "held_two")
        for job in jobs:
            resp = wait_for(
                lambda j=job: _sync_sendevent(sock_path, "ON_HOLD", job=j), timeout_s=5.0
            )
            assert resp["ok"] is True

        def both_held() -> bool:
            r = _sync_control_call(sock_path, {"cmd": "status"})
            return bool(r["ok"]) and all(r["jobs"][job]["on_hold"] for job in jobs)

        wait_for(both_held, timeout_s=5.0)

        listed = _off_hold_all_cli(sock_path, "--dry-run")
        assert listed.returncode == 0, listed.stderr
        assert listed.stdout.split() == list(jobs)

        swept = _off_hold_all_cli(sock_path)
        assert swept.returncode == 0, swept.stderr
        assert all(f"-- {job}" in swept.stdout for job in jobs)
        assert "free_job" not in swept.stdout

        def released() -> bool:
            r = _sync_control_call(sock_path, {"cmd": "status"})
            return bool(r["ok"]) and all(not r["jobs"][job]["on_hold"] for job in jobs)

        wait_for(released, timeout_s=5.0)
        rows = _sync_control_call(sock_path, {"cmd": "status"})["jobs"]
        assert all((row["status"], row["run_number"]) == ("INACTIVE", 0) for row in rows.values())
        assert not [r for r in read_journal(run_root) if r["rec"] == "dispatch"]

        empty = _off_hold_all_cli(sock_path)
        assert empty.returncode == 0, empty.stderr
        assert "no jobs held" in empty.stdout

        assert _sync_sendevent(sock_path, "STARTJOB", job="held_box")["ok"]
        wait_for(
            lambda: (
                _sync_control_call(sock_path, {"cmd": "status"})["jobs"]["held_box"]["status"]
                == "SUCCESS"
            ),
            timeout_s=5.0,
        )
        assert [r["job"] for r in read_journal(run_root) if r["rec"] == "dispatch"] == [
            "held_one",
            "held_two",
        ]
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        close_pipes(proc)


# --------------------------------------------------- 7. status query extensions (11d, DL-46)


def test_status_pending_timers_visible_while_running_then_gone_after_completion(
    short_root: Path,
) -> None:
    """(control-protocol ss4, DL-46): the status response's `pending_timers`
    field mirrors Oracle.pending_timers()'s own liveness rule -- a
    term_run_time deadline shows up while the run is RUNNING (a slow
    FakeAdapter script holds it there) and is gone once the run completes
    naturally, well before the deadline itself would ever fire."""
    text = "insert_job: pte_job\njob_type: c\ncommand: x\nmachine: m1\nterm_run_time: 10\n"

    async def scenario() -> None:
        adapter = FakeAdapter({("pte_job", 1): (0.3, 0)}, default=None)
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="pte_job")
            assert resp["ok"] is True

            async def running() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "pte_job"})
                return r["jobs"]["pte_job"]["status"] == "RUNNING"

            await _wait_for_async(running)
            while_running = await _control_call(server.path, {"cmd": "status", "job": "pte_job"})
            timers = while_running["jobs"]["pte_job"]["pending_timers"]
            assert len(timers) == 1
            assert timers[0]["kind"] == "term_run_time"

            async def done() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "pte_job"})
                return r["jobs"]["pte_job"]["status"] == "SUCCESS"

            await _wait_for_async(done)
            after = await _control_call(server.path, {"cmd": "status", "job": "pte_job"})
            assert after["jobs"]["pte_job"]["pending_timers"] == []
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_log_paths_default_shape_for_a_ran_cmd_job(short_root: Path) -> None:
    """(runner-design ss6, control-protocol ss4, DL-46): with no std_out_file/std_err_file,
    a ran CMD job's log_out/log_err resolve to
    <run_root>/logs/<job>.<run_number>.{out,err} -- job_log_paths()'s
    default shape, the same resolver the LocalCommandAdapter uses."""
    run_root = short_root / "run"
    text = "insert_job: ple_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        adapter = FakeAdapter({("ple_job", 1): (0.05, 0)}, default=None)
        engine, server, loop_task = await _serve(run_root, text, adapter=adapter)
        try:
            await _sendevent(server.path, "STARTJOB", job="ple_job")

            async def dispatched() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "ple_job"})
                return r["jobs"]["ple_job"]["status"] in ("RUNNING", "SUCCESS")

            await _wait_for_async(dispatched)
            resp = await _control_call(server.path, {"cmd": "status", "job": "ple_job"})
            jobs = resp["jobs"]["ple_job"]
            assert jobs["log_out"] == str(run_root / "logs" / "ple_job.1.out")
            assert jobs["log_err"] == str(run_root / "logs" / "ple_job.1.err")
            assert jobs["armed"] is False  # DL-54: the Q3 latch is on the wire
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_log_paths_explicit_std_out_file_honored_per_stream(
    short_root: Path, tmp_path: Path
) -> None:
    """(runner-design ss6, control-protocol ss4, DL-46): an explicit std_out_file is honored
    verbatim; job_log_paths() resolves EACH stream independently, so an
    unset std_err_file still falls back to its own default path rather
    than going along with the explicit std_out_file."""
    run_root = short_root / "run"
    out_file = tmp_path / "custom.out"
    text = f"insert_job: pls_job\njob_type: c\ncommand: x\nmachine: m1\nstd_out_file: {out_file}\n"

    async def scenario() -> None:
        adapter = FakeAdapter({("pls_job", 1): (0.05, 0)}, default=None)
        engine, server, loop_task = await _serve(run_root, text, adapter=adapter)
        try:
            await _sendevent(server.path, "STARTJOB", job="pls_job")

            async def dispatched() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "pls_job"})
                return r["jobs"]["pls_job"]["status"] in ("RUNNING", "SUCCESS")

            await _wait_for_async(dispatched)
            resp = await _control_call(server.path, {"cmd": "status", "job": "pls_job"})
            jobs = resp["jobs"]["pls_job"]
            assert jobs["log_out"] == str(out_file)
            assert jobs["log_err"] == str(run_root / "logs" / "pls_job.1.err")
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_log_paths_never_ran_cmd_without_std_files_is_null(short_root: Path) -> None:
    """(control-protocol ss4, DL-46): a never-started CMD job with no explicit
    std_out_file/std_err_file has nothing to tail -- both fields are null,
    never a guessed run_number-1 path."""
    text = "insert_job: plv_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _control_call(server.path, {"cmd": "status", "job": "plv_job"})
            jobs = resp["jobs"]["plv_job"]
            assert jobs["log_out"] is None
            assert jobs["log_err"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_log_paths_non_cmd_jobs_are_null(short_root: Path, tmp_path: Path) -> None:
    """(control-protocol ss4, DL-46): log_out/log_err are CMD-only -- a BOX
    (no exec spec at all) and an FW job (its own watch_file, not a runner-design ss6
    append target) both report null, running or not."""
    box_root = short_root / "run_box"
    box_text = (
        "insert_job: plb_box\njob_type: b\n\n"
        "insert_job: plb_mem\njob_type: c\ncommand: x\nmachine: m1\nbox_name: plb_box\n"
    )

    async def box_scenario() -> None:
        adapter = FakeAdapter({("plb_mem", 1): (0.05, 0)}, default=None)
        engine, server, loop_task = await _serve(box_root, box_text, adapter=adapter)
        try:
            await _sendevent(server.path, "STARTJOB", job="plb_box")

            async def box_running() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "plb_box"})
                return r["jobs"]["plb_box"]["status"] != "INACTIVE"

            await _wait_for_async(box_running)
            resp = await _control_call(server.path, {"cmd": "status", "job": "plb_box"})
            jobs = resp["jobs"]["plb_box"]
            assert jobs["log_out"] is None
            assert jobs["log_err"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(box_scenario())

    fw_root = short_root / "run_fw"
    watch_file = tmp_path / "watched.txt"
    fw_text = f"insert_job: plf_job\njob_type: f\nwatch_file: {watch_file}\nwatch_interval: 60\n"

    async def fw_scenario() -> None:
        engine, server, loop_task = await _serve(fw_root, fw_text)
        try:
            resp = await _control_call(server.path, {"cmd": "status", "job": "plf_job"})
            jobs = resp["jobs"]["plf_job"]
            assert jobs["log_out"] is None
            assert jobs["log_err"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(fw_scenario())


# ------------------------------- 8. deps/timers verbs + status additions (DL-65)


def test_deps_chain_globals_downstream_and_unknown_job_refused(short_root: Path) -> None:
    """DL-65 `deps` verb (the list-dependencies analog): upstream = the
    entities the job's own condition references (jobs vs globals split, the
    g: prefix stripped), downstream = the oracle's edge-trigger index
    (_referencers) -- who this job wakes. A chain a->b->c with a v(GFLAG)
    atom on b pins all three directions; a condition-free, unreferenced job
    reports three empty lists; an unknown job is refused."""
    text = (
        "insert_job: dp_a\njob_type: c\ncommand: x\nmachine: m1\n\n"
        "insert_job: dp_b\njob_type: c\ncommand: y\nmachine: m1\n"
        "condition: s(dp_a) & v(GFLAG) = go\n\n"
        "insert_job: dp_c\njob_type: c\ncommand: z\nmachine: m1\ncondition: s(dp_b)\n\n"
        "insert_job: dp_d\njob_type: c\ncommand: w\nmachine: m1\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            mid = await _control_call(server.path, {"cmd": "deps", "job": "dp_b"})
            assert _body(mid, engine) == {
                "ok": True,
                "job": "dp_b",
                "upstream": ["dp_a"],
                "upstream_atoms": [
                    {
                        "atom": "s(dp_a)",
                        "job": "dp_a",
                        "kind": "status",
                        "lookback": None,
                        "guard": False,
                        "self": False,
                        "undefined": False,
                        "external": False,
                    },
                    {
                        "atom": "v(GFLAG) = go",
                        "job": None,
                        "kind": "global",
                        "lookback": None,
                        "guard": False,
                        "self": False,
                        "undefined": False,
                        "external": False,
                    },
                ],
                "globals": ["GFLAG"],
                "downstream": ["dp_c"],
                "box_name": None,
                "members": [],
            }

            head = await _control_call(server.path, {"cmd": "deps", "job": "dp_a"})
            assert _body(head, engine) == {
                "ok": True,
                "job": "dp_a",
                "upstream": [],
                "upstream_atoms": [],
                "globals": [],
                "downstream": ["dp_b"],
                "box_name": None,
                "members": [],
            }

            tail = await _control_call(server.path, {"cmd": "deps", "job": "dp_c"})
            assert _body(tail, engine) == {
                "ok": True,
                "job": "dp_c",
                "upstream": ["dp_b"],
                "upstream_atoms": [
                    {
                        "atom": "s(dp_b)",
                        "job": "dp_b",
                        "kind": "status",
                        "lookback": None,
                        "guard": False,
                        "self": False,
                        "undefined": False,
                        "external": False,
                    }
                ],
                "globals": [],
                "downstream": [],
                "box_name": None,
                "members": [],
            }

            solo = await _control_call(server.path, {"cmd": "deps", "job": "dp_d"})
            assert _body(solo, engine) == {
                "ok": True,
                "job": "dp_d",
                "upstream": [],
                "upstream_atoms": [],
                "globals": [],
                "downstream": [],
                "box_name": None,
                "members": [],
            }

            unknown = await _control_call(server.path, {"cmd": "deps", "job": "nope"})
            assert unknown["ok"] is False
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_deps_serves_box_containment_alongside_condition_edges(short_root: Path) -> None:
    """DL-65 review: condition edges alone are not a box's blast radius --
    KILLJOB/ON_HOLD on a box reaches every member with no condition edge in
    sight, so `deps` serves box_name (upward) and members (downward) too."""
    text = (
        "insert_job: bc_box\njob_type: b\n\n"
        "insert_job: bc_m1\njob_type: c\ncommand: x\nmachine: m1\nbox_name: bc_box\n\n"
        "insert_job: bc_m2\njob_type: c\ncommand: y\nmachine: m1\nbox_name: bc_box\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            box = await _control_call(server.path, {"cmd": "deps", "job": "bc_box"})
            assert box["ok"] is True
            assert box["members"] == ["bc_m1", "bc_m2"]
            assert box["box_name"] is None
            member = await _control_call(server.path, {"cmd": "deps", "job": "bc_m1"})
            assert member["box_name"] == "bc_box"
            assert member["members"] == []
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_change_status_on_declared_xinst_ghost_satisfies_a_cross_instance_atom(
    short_root: Path,
) -> None:
    """DL-65: "JOB^INST" with INST a declared insert_xinst is a
    legal CHANGE_STATUS target (SEM-07) -- the store pseudo-entity is created
    on demand and the dependent's cross-instance atom fires. An undeclared
    instance suffix stays refused."""
    text = (
        "insert_xinst: PRD\nxtype: a\n\n"
        "insert_job: xg_dep\njob_type: c\ncommand: x\nmachine: m1\n"
        "condition: s(FEED^PRD, 9999)\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve_virtual_model(short_root / "run", text)
        try:
            refused = await _sendevent(
                server.path,
                "CHANGE_STATUS",
                job="FEED^NOPE",
                status="SUCCESS",
            )
            assert refused["ok"] is False

            resp = await _sendevent(
                server.path,
                "CHANGE_STATUS",
                job="FEED^PRD",
                status="SUCCESS",
            )
            assert resp["ok"] is True

            async def dep_fired() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "xg_dep"})
                return r["ok"] and r["jobs"]["xg_dep"]["status"] == "SUCCESS"

            await _wait_for_async(dep_fired)

            # the ghost is now a store-only row: visible in status, nulls for
            # its catalog placement (the DL-65 status additions)
            ghost = await _control_call(server.path, {"cmd": "status", "job": "FEED^PRD"})
            assert ghost["ok"] is True
            row = ghost["jobs"]["FEED^PRD"]
            assert row["status"] == "SUCCESS"
            assert row["job_type"] is None and row["box_name"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_timers_oracle_deadlines_due_ordered_no_schedule_entries_without_scheduler(
    short_root: Path,
) -> None:
    """DL-65 `timers` verb, oracle half: two jobs held RUNNING by an inert
    adapter each arm a term_run_time deadline (1 and 2 minutes out); the
    response carries exactly {due, job, kind} per entry, due-ordered. With
    no scheduler wired in, no kind:"schedule" entry exists at all -- the
    section is simply absent, not an error."""
    text = (
        "insert_job: tm_one\njob_type: c\ncommand: x\nmachine: m1\nterm_run_time: 1\n\n"
        "insert_job: tm_two\njob_type: c\ncommand: y\nmachine: m1\nterm_run_time: 2\n"
    )

    async def scenario() -> None:
        adapter = FakeAdapter(default=None)  # unscripted: park RUNNING forever
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            for job in ("tm_one", "tm_two"):
                resp = await _sendevent(server.path, "STARTJOB", job=job)
                assert resp["ok"] is True

            async def both_running() -> bool:
                r = await _control_call(server.path, {"cmd": "status"})
                return all(r["jobs"][j]["status"] == "RUNNING" for j in ("tm_one", "tm_two"))

            await _wait_for_async(both_running)
            resp = await _control_call(server.path, {"cmd": "timers"})
            assert resp["ok"] is True
            entries = resp["timers"]
            assert [set(e) for e in entries] == [{"due", "job", "kind"}] * 2
            assert [e["job"] for e in entries] == ["tm_one", "tm_two"]  # 1min before 2min
            assert [e["kind"] for e in entries] == ["term_run_time", "term_run_time"]
            assert entries[0]["due"] < entries[1]["due"]  # ISO strings order chronologically
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_timers_merges_scheduler_next_ticks_due_ordered(short_root: Path) -> None:
    """DL-65 `timers` verb, scheduler half: with a Scheduler wired in, each
    scheduled job's NEXT calendar tick (Scheduler.upcoming()) joins the
    oracle deadlines as kind:"schedule", one due-ordered list. A parked
    term_run_time deadline (~1 minute out) sorts before a start_times tick
    ~2 hours out; the schedule entry's due is the exact tick instant."""
    now = RealClock().now()
    tick = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
    text = (
        "insert_job: tm_run\njob_type: c\ncommand: x\nmachine: m1\nterm_run_time: 1\n\n"
        "insert_job: sch_job\njob_type: c\ncommand: y\nmachine: m1\n"
        f'date_conditions: 1\ndays_of_week: all\nstart_times: "{tick:%H:%M}"\n'
    )
    scheduler = Scheduler(lower_source(text), start=now)

    async def scenario() -> None:
        adapter = FakeAdapter(default=None)
        engine, server, loop_task = await _serve(
            short_root / "run", text, adapter=adapter, scheduler=scheduler
        )
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="tm_run")
            assert resp["ok"] is True

            async def running() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "tm_run"})
                return r["jobs"]["tm_run"]["status"] == "RUNNING"

            await _wait_for_async(running)
            resp = await _control_call(server.path, {"cmd": "timers"})
            assert resp["ok"] is True
            entries = resp["timers"]
            assert [(e["job"], e["kind"]) for e in entries] == [
                ("tm_run", "term_run_time"),
                ("sch_job", "schedule"),
            ]
            assert entries[1]["due"] == tick.isoformat()
            assert entries[0]["due"] < entries[1]["due"]
            status = await _control_call(
                server.path, {"cmd": "status", "job": "sch_job", "schedule_accounting": True}
            )
            observed = status["jobs"]["sch_job"]
            assert observed["next_scheduled_at"] == entries[1]["due"]
            assert observed["schedule_accounting"] == {"retained": [], "open_busy": 0}
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_timers_synthesizes_a_filewatch_row_and_status_gains_watching_for_live_fw(
    short_root: Path,
) -> None:
    """DL-68 filewatch visibility: a live FW run (an in-flight adapter task,
    nothing else) gets one synthesized due-less timers row after the dated
    ones -- {due: null, kind: "filewatch", detail: "watching <file> every
    <N>s, min_size <n>"} -- and its status payload gains a "watching" dict.
    The parked CMD job proves the key is FW-only, and before STARTJOB the FW
    job has neither row nor key (not live = not watching)."""
    text = (
        "insert_job: fwv_cmd\njob_type: c\ncommand: x\nmachine: m1\nterm_run_time: 1\n\n"
        "insert_job: fwv_fw\njob_type: f\nwatch_file: /nonexistent/fwv.dat\n"
        "watch_interval: 5\nwatch_file_min_size: 12\nmachine: m1\n"
    )

    async def scenario() -> None:
        adapter = FakeAdapter(default=None)  # parks both jobs live forever
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            before = await _control_call(server.path, {"cmd": "status"})
            assert "watching" not in before["jobs"]["fwv_fw"]
            resp = await _control_call(server.path, {"cmd": "timers"})
            assert resp["timers"] == []

            for job in ("fwv_cmd", "fwv_fw"):
                resp = await _sendevent(server.path, "STARTJOB", job=job)
                assert resp["ok"] is True

            async def both_running() -> bool:
                r = await _control_call(server.path, {"cmd": "status"})
                return all(r["jobs"][j]["status"] == "RUNNING" for j in ("fwv_cmd", "fwv_fw"))

            await _wait_for_async(both_running)
            resp = await _control_call(server.path, {"cmd": "timers"})
            assert resp["ok"] is True
            entries = resp["timers"]
            assert [(e["job"], e["kind"]) for e in entries] == [
                ("fwv_cmd", "term_run_time"),  # dated rows first
                ("fwv_fw", "filewatch"),
            ]
            fw_row = entries[1]
            assert fw_row["due"] is None
            # path-first, no "watching" prefix: kind already says filewatch
            # and the redundant word pushed the path off narrow panes
            assert fw_row["detail"] == "/nonexistent/fwv.dat every 5s, min_size 12"

            status = await _control_call(server.path, {"cmd": "status"})
            assert status["jobs"]["fwv_fw"]["watching"] == {
                "file": "/nonexistent/fwv.dat",
                "interval": 5,
                "min_size": 12,
            }
            assert "watching" not in status["jobs"]["fwv_cmd"]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_timers_and_status_drop_the_filewatch_row_once_the_fw_run_completes(
    short_root: Path,
) -> None:
    """DL-68 filewatch visibility, completion side: a watch is live ONLY
    while the adapter task is in-flight (`Engine._live`) -- once the FW job
    finishes, both the synthesized `timers` row and status's "watching" key
    must be gone, not just stale. Distinguishes "gone because completed"
    from the earlier test's "absent because never started"."""
    text = (
        "insert_job: fwc_fw\njob_type: f\nwatch_file: /nonexistent/fwc.dat\n"
        "watch_interval: 5\nmachine: m1\n"
    )

    async def scenario() -> None:
        adapter = FakeAdapter({("fwc_fw", 1): (0.05, 0)})  # completes fast, then quiet
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _sendevent(server.path, "STARTJOB", job="fwc_fw")
            assert resp["ok"] is True

            async def running() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "fwc_fw"})
                return r["jobs"]["fwc_fw"]["status"] == "RUNNING"

            await _wait_for_async(running)
            mid = await _control_call(server.path, {"cmd": "timers"})
            assert [e["kind"] for e in mid["timers"]] == ["filewatch"]
            mid_status = await _control_call(server.path, {"cmd": "status", "job": "fwc_fw"})
            assert "watching" in mid_status["jobs"]["fwc_fw"]

            async def done() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "fwc_fw"})
                return r["jobs"]["fwc_fw"]["status"] == "SUCCESS"

            await _wait_for_async(done)
            after_timers = await _control_call(server.path, {"cmd": "timers"})
            assert after_timers["timers"] == []
            after_status = await _control_call(server.path, {"cmd": "status", "job": "fwc_fw"})
            assert "watching" not in after_status["jobs"]["fwc_fw"]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_job_type_and_box_name_for_members_boxes_and_store_ghosts(
    short_root: Path,
) -> None:
    """DL-65 status additions: catalog placement rides every status row --
    a member reports its job_type and owning box, the box itself reports
    job_type BOX with box_name null. A store-only ghost (a STATUS event for
    a name outside the catalog -- CHANGE_STATUS's injection parity -- creates
    the JobRuntime lazily) has no catalog row at all: job_type and box_name
    are both null, yet the single-job status query still resolves it."""
    text = (
        "insert_job: bx_box\njob_type: b\n\n"
        "insert_job: bx_mem\njob_type: c\ncommand: x\nmachine: m1\nbox_name: bx_box\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _control_call(server.path, {"cmd": "status"})
            assert resp["jobs"]["bx_mem"]["job_type"] == "CMD"
            assert resp["jobs"]["bx_mem"]["box_name"] == "bx_box"
            assert resp["jobs"]["bx_box"]["job_type"] == "BOX"
            assert resp["jobs"]["bx_box"]["box_name"] is None

            engine.inject(
                Event(
                    at=engine.clock.now(),
                    kind="STATUS",
                    payload={"job": "gh_ghost", "status": "SUCCESS"},
                )
            )

            async def ghost_visible() -> bool:
                r = await _control_call(server.path, {"cmd": "status"})
                return "gh_ghost" in r["jobs"]

            await _wait_for_async(ghost_visible)
            single = await _control_call(server.path, {"cmd": "status", "job": "gh_ghost"})
            assert single["ok"] is True
            ghost = single["jobs"]["gh_ghost"]
            assert ghost["status"] == "SUCCESS"
            assert ghost["job_type"] is None
            assert ghost["box_name"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_spec_drift_null_without_fingerprint(short_root: Path) -> None:
    """DL-65 spec_drift, the embedder shape: a server started without an
    estate fingerprint has nothing to check against -- the flag is null,
    never false (unknown is not 'clean')."""
    text = "insert_job: nf_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _control_call(server.path, {"cmd": "status"})
            assert resp["ok"] is True
            assert resp["spec_drift"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_spec_drift_false_then_true_on_rewrite_with_lazy_interval(
    short_root: Path,
) -> None:
    """DL-65 spec_drift, the `dsl41 run` shape: with a matching sha256
    fingerprint the flag is false; rewriting the file flips it to true only
    once the DRIFT_CHECK_INTERVAL_S lazy re-check runs (forced here by
    clearing _drift_checked_at, the test seam for the 15s interval). The
    cache cuts both ways: restoring the original bytes WITHOUT forcing a
    re-check still reports true -- the flag is a sampled hint, not a live
    watch."""
    text = "insert_job: fp_job\njob_type: c\ncommand: x\nmachine: m1\n"
    estate = short_root / "estate.jil"
    estate.write_text(text, encoding="utf-8")
    fingerprint = {str(estate): hashlib.sha256(estate.read_bytes()).hexdigest()}

    async def scenario() -> None:
        engine, server, loop_task = await _serve(
            short_root / "run", text, estate_fingerprint=fingerprint
        )
        try:
            clean = await _control_call(server.path, {"cmd": "status"})
            assert clean["spec_drift"] is False

            estate.write_text(text + "/* touched */\n", encoding="utf-8")
            cached = await _control_call(server.path, {"cmd": "status"})
            assert cached["spec_drift"] is False  # within the 15s interval: stale-clean

            server._drift_checked_at = None  # force the lazy re-check
            drifted = await _control_call(server.path, {"cmd": "status"})
            assert drifted["spec_drift"] is True

            estate.write_text(text, encoding="utf-8")  # restore, but do NOT force
            still = await _control_call(server.path, {"cmd": "status"})
            assert still["spec_drift"] is True
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_cli_query_predicates_require_job_and_unknown_verb_lists_them() -> None:
    """DL-65 CLI arg validation, in-process (both paths exit before touching
    the socket): a predicate without --job exits 2; an unknown verb's error
    listing now includes the new verbs and predicates."""
    result = cli_runner.invoke(app, ["query", "is-success", "--socket", "/nonexistent.sock"])
    assert result.exit_code == 2
    assert "--job" in result.output

    result = cli_runner.invoke(app, ["query", "bogus", "--socket", "/nonexistent.sock"])
    assert result.exit_code == 2
    assert "deps" in result.output
    assert "timers" in result.output
    assert "is-success" in result.output
    assert "is-failed" in result.output


def test_cli_brief_flags_include_the_armed_latch_in_ihna_order() -> None:
    """DL-68 review: `query status --brief` and the TUI jobs table render
    the same flags column from the same status payload -- the armed latch
    (SEM-32) must show as A on the headless skim too, after I/H/N."""
    from dsl41.cli_control import _brief_flags

    all_on = {"on_ice": True, "on_hold": True, "on_noexec": True, "armed": True}
    assert _brief_flags(all_on) == "IHNA"
    assert _brief_flags({"armed": True}) == "A"
    assert _brief_flags({"status": "INACTIVE"}) == ""


# ---------------------------------------- revision-bearing reads (DL-87, ss6)


def test_global_read_answers_named_absence_and_presence_with_revisions(
    short_root: Path,
) -> None:
    """concurrency-model ss6: `global` / `globals` answer NAMED entities with
    {present, value, state_rev} and insert nothing.

    The naming is the whole point. A map of the globals that happen to exist
    cannot express the absence a conditional create has to condition on, so an
    unset name comes back present:false at revision 0 rather than missing --
    and 0 means absent unambiguously, because the catalog seed is itself an
    input and anything that exists is at 1 or more."""
    text = (
        "insert_global: DECLARED\nvalue: go\n\n"
        "insert_job: gj\njob_type: c\ncommand: x\nmachine: m1\n"
    )

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _control_call(server.path, {"cmd": "global", "name": "DECLARED"})
            assert resp["ok"] is True
            assert resp["globals"] == {"DECLARED": {"present": True, "value": "go", "state_rev": 1}}

            resp = await _control_call(server.path, {"cmd": "global", "name": "NEVER_SET"})
            assert resp["globals"]["NEVER_SET"] == {
                "present": False,
                "value": None,
                "state_rev": 0,
            }

            # the read INSERTED nothing -- asking about a name must not create it
            assert "NEVER_SET" not in engine.oracle.store.globals_

            resp = await _sendevent(server.path, "SET_GLOBAL", name="NEVER_SET", value="now")
            assert resp["ok"] is True

            async def landed() -> bool:
                r = await _control_call(server.path, {"cmd": "global", "name": "NEVER_SET"})
                return bool(r["globals"]["NEVER_SET"]["present"])

            await _wait_for_async(landed)
            resp = await _control_call(
                server.path, {"cmd": "globals", "names": ["DECLARED", "NEVER_SET", "STILL_NOT"]}
            )
            assert resp["globals"] == {
                "DECLARED": {"present": True, "value": "go", "state_rev": 1},
                "NEVER_SET": {"present": True, "value": "now", "state_rev": 1},
                "STILL_NOT": {"present": False, "value": None, "state_rev": 0},
            }
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_globals_read_refuses_a_malformed_request(short_root: Path) -> None:
    """`globals` needs a list and every name must be a string: a silent
    coercion here would hand a client a confident answer about an entity it
    never asked for."""
    text = "insert_job: gj2\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            resp = await _control_call(server.path, {"cmd": "globals", "names": "DECLARED"})
            assert resp["ok"] is False and "list of names" in resp["error"]
            resp = await _control_call(server.path, {"cmd": "globals", "names": [7]})
            assert resp["ok"] is False and "must be a string" in resp["error"]
            resp = await _control_call(server.path, {"cmd": "global"})
            assert resp["ok"] is False and "must be a string" in resp["error"]
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_status_publishes_the_revision_a_precondition_would_name(short_root: Path) -> None:
    """DL-87: a client that acts on what it saw must be able to say what it
    saw. The revision moves once per input that changed the job -- the whole
    STARTJOB cascade here is one input, not one per transition."""
    text = "insert_job: rev_j\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        adapter = FakeAdapter(default=None)  # park RUNNING: one input, then quiet
        engine, server, loop_task = await _serve(short_root / "run", text, adapter=adapter)
        try:
            resp = await _control_call(server.path, {"cmd": "status", "job": "rev_j"})
            before = resp["jobs"]["rev_j"]["state_rev"]

            resp = await _sendevent(server.path, "STARTJOB", job="rev_j")
            assert resp["ok"] is True

            async def running() -> bool:
                r = await _control_call(server.path, {"cmd": "status", "job": "rev_j"})
                return r["jobs"]["rev_j"]["status"] == "RUNNING"

            await _wait_for_async(running)
            resp = await _control_call(server.path, {"cmd": "status", "job": "rev_j"})
            # INACTIVE -> STARTING -> RUNNING plus the run_number bump, all one
            # input: exactly one revision, or `expect` is unusable
            assert resp["jobs"]["rev_j"]["state_rev"] == before + 1
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


# ------------------------------ a lost round trip has two readings (DL-92, S7c)


def test_a_request_that_never_left_is_not_the_same_failure_as_one_with_no_answer(
    short_root: Path,
) -> None:
    """`roundtrip` raises one exception type for two facts, and the CLI turns
    the difference into two exit codes (2 refused / 4 unknown), so the split
    has to be made where the transport is -- at the write, not at the caller.

    The distinction is not academic: the engine fsyncs an attempt BEFORE it
    feeds it, so a connection that dies after the write may well have died
    over a command that is already durably admitted. Reading that as a
    refusal tells an operator to send it again, which is how it applies
    twice."""
    from dsl41.runner_control import ControlClientError, roundtrip

    missing = short_root / "nobody.sock"
    with pytest.raises(ControlClientError) as never:
        roundtrip(missing, {"cmd": "status"})
    assert never.value.delivered is False  # nothing was written anywhere

    path = short_root / "hangup.sock"
    server = socket_mod.socket(socket_mod.AF_UNIX)
    server.bind(str(path))
    server.listen(1)

    def hang_up() -> None:
        conn, _ = server.accept()
        conn.recv(65536)  # take the request, answer nothing
        conn.close()

    thread = threading.Thread(target=hang_up)
    thread.start()
    try:
        with pytest.raises(ControlClientError) as lost:
            roundtrip(path, {"cmd": "status"})
        # an empty read is not an OSError: it falls out of the loop and lands
        # on json.loads(b""), which is why the delivered arm catches ValueError
        # as well and why this test exists rather than a mutation of the flag
        assert lost.value.delivered is True
    finally:
        thread.join(timeout=5)
        server.close()


def test_a_reply_that_is_not_an_object_was_still_delivered(short_root: Path) -> None:
    """The last arm: the engine answered, and answered something this client
    cannot read. The command reached it, so the answer to "did it apply" is
    still "no idea"."""
    from dsl41.runner_control import ControlClientError, roundtrip

    path = short_root / "notobject.sock"
    server = socket_mod.socket(socket_mod.AF_UNIX)
    server.bind(str(path))
    server.listen(1)

    def answer_a_list() -> None:
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(b"[1, 2, 3]\n")
        conn.close()

    thread = threading.Thread(target=answer_a_list)
    thread.start()
    try:
        with pytest.raises(ControlClientError) as lost:
            roundtrip(path, {"cmd": "status"})
        assert lost.value.delivered is True
        assert "not a JSON object" in str(lost.value)
    finally:
        thread.join(timeout=5)
        server.close()


def test_the_cli_maps_every_mutation_outcome_including_the_two_transport_ones(
    monkeypatch, capsys
) -> None:
    """DL-92's exit contract, whole, at the one helper both mutating verbs go
    through. Four codes for four answers, and -- since S7c -- two readings of
    NO answer, because a request that never left and one that left and was
    not answered are different facts about the same silence.

    Table-driven so that adding a fifth outcome without a code fails here,
    rather than defaulting to 0 in front of an operator."""
    import dsl41.runner_control as control_mod
    from dsl41.cli_control import _mutate
    from dsl41.runner_control import ControlClientError

    request = control_mod.command(
        "STARTJOB", {"job": "j"}, key="job:j", revision=1, baseline_id="b", request_id="req-7"
    )
    not_connected = ControlClientError("no such file")
    not_connected.__cause__ = FileNotFoundError()
    cases: list[tuple[object, int, bool]] = [
        ({"ok": True, "index": 3}, 0, False),
        ({"ok": False, "refused": True, "error": "no expect"}, 2, False),
        ({"ok": False, "decision": "rejected", "index": 4}, 3, False),
        ({"ok": False, "error": "no decision within 5.0s"}, 4, True),
        (not_connected, 2, False),
        (ControlClientError("engine hung up", delivered=True), 4, True),
    ]
    for answer, code, names_the_id in cases:

        def fake_roundtrip(_path, _request, *, answer=answer, **_kw):
            if answer is not not_connected:
                _kw["before_send"]()
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(control_mod, "roundtrip", fake_roundtrip)
        with pytest.raises(typer.Exit) as exit_info:
            _mutate(Path("/nowhere.sock"), request)
        assert exit_info.value.exit_code == code, answer
        err = capsys.readouterr().err
        # the id is the only thing that makes a retry safe, so every outcome
        # that may still apply has to carry the ADVICE to retry under it and
        # no other outcome may. The bare flag is no longer the signal: since
        # DL-217 the pre-send line prints it before every mutation, as a
        # record, whatever the outcome
        assert (
            "retry ONLY as --request-id req-7 --expect 1 --baseline b" in err
        ) is names_the_id, answer
        assert ("sending: --request-id req-7 --expect 1 --baseline b" in err) is (
            answer is not not_connected
        ), answer


_SEAL_JIL = "insert_job: seal_flight_job\njob_type: c\ncommand: x\nmachine: m1\n"


def _in_flight(in_flight_request_id: str) -> dict[str, object]:
    return {
        "ok": False,
        "refused": True,
        "code": "seal_in_flight",
        "error": f"a boundary is already in flight (request_id {in_flight_request_id}, frozen)",
        "in_flight_request_id": in_flight_request_id,
    }


# ------------------------------------ the wire reads what it is sent (DL-151)


class _RawServer:
    """A control socket that answers one canned line and then HOLDS the
    connection open.

    Three client-side failures need answers no real engine gives: a refusal
    on a connection the server keeps (ss2), a line past the ceiling, and a
    torn ack. Blocking, in a thread, so a CLI subprocess can meet it."""

    def __init__(self, path: Path, answer: bytes) -> None:
        self.path = path
        self.answer = answer
        self._stop = threading.Event()
        self._sock = socket_mod.socket(socket_mod.AF_UNIX)
        self._sock.bind(str(path))
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self._served: list[tuple[threading.Thread, socket_mod.socket]] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            served = threading.Thread(target=self._serve_one, args=(conn,), daemon=True)
            self._served.append((served, conn))
            served.start()

    def _serve_one(self, conn: socket_mod.socket) -> None:
        with conn:
            try:
                conn.recv(65536)
                conn.sendall(self.answer)
                while not self._stop.wait(0.05):
                    pass  # the caller must not be able to wait for our hangup
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join()  # its accept times out within 0.2 s and sees the stop
        for served, conn in self._served:
            with contextlib.suppress(OSError):
                conn.shutdown(socket_mod.SHUT_RDWR)  # a recv waiting on a silent client returns
            served.join()
        self.path.unlink(missing_ok=True)


async def _fake_answer_server(path: Path, answer: bytes) -> asyncio.Server:
    """The async twin of `_RawServer`, for the two `ControlClient` doors."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(answer)
        await writer.drain()
        await reader.readline()  # hold until the client hangs up
        writer.close()

    return await asyncio.start_unix_server(handle, path=str(path))


def test_a_deeply_nested_request_is_answered_bad_request_and_stays_in_sync(
    short_root: Path,
) -> None:
    """ss2: a line the decoder cannot read is a BAD REQUEST, and the stream
    stays in sync. Deep nesting raises RecursionError rather than
    JSONDecodeError, and before DL-151 it escaped the framing gate and the
    connection died unreplied -- the DL-149 escape class, one door on."""
    from dsl41.runner_adapters import LINE_LIMIT

    text = "insert_job: nest_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            reader, writer = await asyncio.open_unix_connection(str(server.path), limit=LINE_LIMIT)
            try:
                deep = b"[" * 100_000 + b"]" * 100_000
                assert len(deep) < LINE_LIMIT  # the ceiling is not what refuses it
                writer.write(deep + b"\n")
                await writer.drain()
                answer = json.loads(await asyncio.wait_for(reader.readline(), timeout=5.0))
                assert answer["ok"] is False and answer["refused"] is True
                assert answer["code"] == "malformed_request"
                assert answer["error"].startswith("bad request: ")
                writer.write(json.dumps(_versioned({"cmd": "status"})).encode() + b"\n")
                await writer.drain()
                second = json.loads(await asyncio.wait_for(reader.readline(), timeout=5.0))
                assert second["ok"] is True  # the next line on the same connection
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_exit_code_true_is_not_an_integer_at_the_wire(short_root: Path) -> None:
    """ss3: `exit_code` is an optional INT. `true` is an int in Python, so
    it reached the WAL and the store as one -- the gate now excludes bool,
    like the envelope's own gates always have."""
    text = "insert_job: bool_job\njob_type: c\ncommand: x\nmachine: m1\n"
    run_root = short_root / "run"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(run_root, text)
        try:
            wal_before = len(read_journal(run_root))
            refused = await _sendevent(
                server.path,
                "CHANGE_STATUS",
                job="bool_job",
                status="SUCCESS",
                exit_code=True,
            )
            assert refused["ok"] is False and refused["refused"] is True
            assert refused["error"] == "exit_code must be an integer"
            assert len(read_journal(run_root)) == wal_before  # nothing admitted
            status = await _control_call(server.path, {"cmd": "status", "job": "bool_job"})
            assert status["jobs"]["bool_job"]["exit_code"] is None
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_true_is_not_a_sequence_number_on_trace_or_subscribe(short_root: Path) -> None:
    """The same bool-as-int door on the two `since` gates: a read that names
    `true` as its cursor is a bad request, not a read from record 1."""
    text = "insert_job: seq_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "run", text)
        try:
            traced = await _control_call(server.path, {"cmd": "trace", "since": True})
            assert traced["ok"] is False
            assert traced["error"] == "since must be an integer trace seq"
            assert traced["code"] == "invalid_argument"
            reader, writer = await asyncio.open_unix_connection(str(server.path))
            try:
                writer.write(
                    json.dumps(_versioned({"cmd": "subscribe", "since": True})).encode() + b"\n"
                )
                await writer.drain()
                answer = json.loads(await asyncio.wait_for(reader.readline(), timeout=5.0))
                assert answer == {
                    "ok": False,
                    "code": "invalid_argument",
                    "error": "since must be an integer seq",
                }
            finally:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        finally:
            await _teardown(engine, server, loop_task)

    asyncio.run(scenario())


def test_an_unreadable_response_line_leaves_as_a_delivered_client_error(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ss1: every failure this client meets leaves as ControlClientError. A
    response line past the ceiling makes readline raise ValueError, which
    used to escape raw -- and its `delivered` reading was lost with it."""
    import dsl41.runner_control as control_mod
    from dsl41.runner_control import ControlClient, ControlClientError

    monkeypatch.setattr(control_mod, "LINE_LIMIT", 64)

    async def scenario() -> None:
        path = short_root / "fake.sock"
        server = await _fake_answer_server(path, b"x" * 4096)
        client = ControlClient(path)
        try:
            with pytest.raises(ControlClientError) as caught:
                await client.request({"cmd": "status"})
            assert caught.value.delivered is True
            assert "unreadable response line" in str(caught.value)
        finally:
            await client.close()
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_a_subscribe_ack_that_cannot_be_read_leaves_as_a_client_error(
    short_root: Path,
) -> None:
    """ss1, the same promise on the other transport: a torn ack and a
    non-object ack both left `subscribe` raising a raw decode error."""
    from dsl41.runner_control import ControlClient, ControlClientError

    async def drain(path: Path) -> None:
        client = ControlClient(path)
        try:
            async for _record in client.subscribe():
                pass
        finally:
            await client.close()

    async def scenario() -> None:
        for answer, expected in ((b'{"ok": tru\n', "bad subscribe ack"), (b"[]\n", "not a JSON")):
            path = short_root / f"ack-{len(answer)}.sock"
            server = await _fake_answer_server(path, answer)
            try:
                with pytest.raises(ControlClientError) as caught:
                    await drain(path)
                assert expected in str(caught.value)
            finally:
                server.close()
                await server.wait_closed()

    asyncio.run(scenario())


def test_the_one_shot_client_reads_under_the_line_ceiling(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ss6: open every connection with an explicit LINE_LIMIT. The blocking
    client accumulated until the line ended -- a peer that never ends one
    grew the buffer until the caller died."""
    import dsl41.runner_control as control_mod
    from dsl41.runner_control import ControlClientError, roundtrip

    monkeypatch.setattr(control_mod, "LINE_LIMIT", 64)
    path = short_root / "ceiling.sock"
    server = _RawServer(path, b"y" * 4096)
    try:
        with pytest.raises(ControlClientError) as caught:
            roundtrip(path, {"cmd": "status"}, timeout=5.0)
        assert "over the 64-byte limit" in str(caught.value)
        assert caught.value.delivered is True
    finally:
        server.close()


def test_cli_subscribe_exits_nonzero_on_a_refused_ack_instead_of_blocking(
    short_root: Path,
) -> None:
    """A refusal does not close the connection (ss2), so a client that never
    reads the ack prints the refusal, exits 0 and then waits forever for
    records that can never come. `query subscribe` reads it now."""
    path = short_root / "refuse.sock"
    server = _RawServer(path, b'{"error": "this run has no journal", "ok": false}\n')
    try:
        done = _query_cli(path, "subscribe")
    finally:
        server.close()
    assert done.returncode == 2
    assert "this run has no journal" in done.stderr
    assert done.stdout == ""


# ------------------------------------ subscribe_lines is a client too (DL-172)
#
# `_stream_subscribe`'s protocol half moved into `subscribe_lines`, beside
# `roundtrip`. The CLI-level refusal test above already proves the ss2/
# DL-151 promise end to end through a real subprocess; these two prove it
# at the function itself, the way `test_a_subscribe_ack_that_cannot_be_read_
# leaves_as_a_client_error` already does for `ControlClient.subscribe`.


def test_dl172_subscribe_lines_reads_a_refusal_ack_without_blocking_on_the_open_connection(
    short_root: Path,
) -> None:
    """A refusal does not close the connection (ss2), so reading the ack at
    all must raise -- not the first read after it -- or a caller would
    believe it is streaming and then wait forever for records that can
    never come (DL-151)."""
    from dsl41.runner_control import ControlClientError, subscribe_lines

    path = short_root / "dl172-refuse.sock"
    server = _RawServer(path, b'{"error": "this run has no journal", "ok": false}\n')
    try:
        with pytest.raises(ControlClientError) as caught:
            next(subscribe_lines(path, {"cmd": "subscribe"}))
        assert "this run has no journal" in str(caught.value)
    finally:
        server.close()


def test_dl172_subscribe_lines_refuses_a_record_line_over_the_limit(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ss6's bounded read applies to every line, not only the ack: a record
    line that runs past the stream line limit (`SUBSCRIBER_BACKLOG_BYTES`
    since DL-267) unterminated is unreadable and the stream cannot resync
    past it, so it raises rather than yielding a truncated line (DL-151)."""
    import dsl41.runner_control as control_mod
    from dsl41.runner_control import ControlClientError, subscribe_lines

    monkeypatch.setattr(control_mod, "SUBSCRIBER_BACKLOG_BYTES", 64)  # the stream line limit
    path = short_root / "dl172-overlimit.sock"
    ack = b'{"ok": true, "subscribed": true}\n'
    server = _RawServer(path, ack + b"z" * 100)
    try:
        lines = subscribe_lines(path, {"cmd": "subscribe"})
        assert next(lines) == '{"ok": true, "subscribed": true}'
        with pytest.raises(ControlClientError) as caught:
            next(lines)
        assert "over the 64-byte limit" in str(caught.value)
    finally:
        server.close()


# ------------------------------------------------------------------ DL-264
# CHANGE_STATUS refuses a status the oracle cannot apply, and the
# composition test proves every payload value framing accepts applies.

_STATUS_JIL = "insert_job: st_job\njob_type: c\ncommand: x\nmachine: localhost\n"
_XINST_JIL = "insert_xinst: PRD\nxtype: a\n\n" + _STATUS_JIL


def _inputs_and_decisions(run_root: Path) -> tuple[list[dict], list[dict]]:
    records = read_journal(run_root)
    return (
        [r for r in records if r.get("rec") == "input"],
        [r for r in records if r.get("rec") == "decision"],
    )


@pytest.mark.parametrize("target", ["st_job", "FEED^PRD"])
@pytest.mark.parametrize("status", sorted(get_args(JobStatus)))
def test_dl264_change_status_applies_or_is_refused_before_the_wal(
    short_root: Path, status: str, target: str
) -> None:
    """Every JobStatus, through the real socket, for a catalog job and for a
    SEM-07 JOB^INST pseudo-entity. An injectable status applies with a durable
    decision that replays. QUE_WAIT is refused with the WAL untouched and no
    index consumed. Either way the engine stays up, and a following ordinary
    command applies and survives a resume of the same run root."""
    run_root = short_root / "run"
    injectable = status in INJECTABLE_STATUSES
    catalog = lower_source(_XINST_JIL)

    async def scenario() -> Engine:
        engine, server, loop_task = await _serve(run_root, _XINST_JIL)
        try:
            assert engine.journal is not None
            wal_path = engine.journal.path
            assert wal_path is not None and wal_path.name == "engine.db"  # the store
            wal_before = engine.journal.last_seq
            records_before = len(read_journal(wal_path))
            index_before = engine.frontiers.committed_index
            resp = await _sendevent(server.path, "CHANGE_STATUS", job=target, status=status)
            if injectable:
                assert resp["ok"] is True
                assert engine.frontiers.committed_index == index_before + 1
                inputs, decisions = _inputs_and_decisions(run_root)
                sent = [r for r in inputs if r["kind"] == "STATUS" and r["source"] == "control"]
                assert [r["payload"]["status"] for r in sent] == [status]
                assert [d["decision"] for d in decisions if d["index"] == sent[0]["seq"]] == [
                    "applied"
                ]
                assert engine.oracle.store.job[target].status == status
            else:
                assert resp["ok"] is False
                assert resp["refused"] is True
                assert resp["code"] == "status_not_injectable"
                assert status in resp["error"]
                for name in sorted(INJECTABLE_STATUSES):
                    assert name in resp["error"]
                # not one record of any kind, indexed or not
                assert engine.journal.last_seq == wal_before
                assert len(read_journal(wal_path)) == records_before
                assert engine.frontiers.committed_index == index_before
            assert not loop_task.done()  # the engine stays up
            follow = await _sendevent(server.path, "SET_GLOBAL", name="G_AFTER", value="1")
            assert follow["ok"] is True
            assert engine.oracle.store.globals_["G_AFTER"].value == "1"
        finally:
            await _teardown(engine, server, loop_task)
        # the log replays from nothing, and the same run root resumes
        replayed = Oracle(catalog)
        replay_inputs(replayed, read_journal(run_root))
        assert replayed.store.globals_["G_AFTER"].value == "1"
        if injectable:
            assert replayed.store.job[target].status == status
        resumed = await resume_run(
            catalog,
            run_root,
            clock=RealClock(),
            adapters={"CMD": FakeAdapter()},
        )
        try:
            assert resumed.oracle.store.globals_["G_AFTER"].value == "1"
            assert resumed.frontiers.applied_index == resumed.frontiers.committed_index
        finally:
            await resumed.shutdown()
            assert resumed.journal is not None
            resumed.journal.close()
        return resumed

    asyncio.run(scenario())


def test_dl264_the_injectable_set_is_every_status_but_que_wait() -> None:
    assert set(get_args(JobStatus)) - INJECTABLE_STATUSES == {"QUE_WAIT"}
    assert INJECTABLE_STATUSES < STATUSES  # STATUSES stays the full parse alphabet


def test_dl264_everything_framing_accepts_applies_to_the_oracle(tmp_path: Path) -> None:
    """DL-264's composition test. Offer `_event_for` every name in the
    oracle's event alphabet (`get_args(EventKind)`), plus `CHANGE_STATUS`,
    the wire name of `STATUS`, each with a payload that carries every field
    framing reads (job, name, value). `CHANGE_STATUS` and `STATUS` are also offered every status in
    `STATUSES`, with and without an exit code, on a catalog job and on a
    JOB^INST pseudo-entity. Whatever framing accepts must apply to an oracle
    without an OracleError, from a fresh state and with the job running.
    A schedule clear composes through admission with its required job revision. A
    new verb branch in `_event_for` that frames an event the oracle refuses
    fails here without an edit to this test, provided its name is in the
    event alphabet."""
    from dsl41.runner_clock import VirtualClock

    catalog = lower_source(_XINST_JIL)
    engine = start_run(
        catalog,
        tmp_path / "run",
        clock=VirtualClock(start=datetime(2026, 7, 1, 8, 0)),
        adapters={"CMD": FakeAdapter()},
    )
    try:
        server = ControlServer(engine, tmp_path / "control.sock")
        fields: dict[str, object] = {"job": "st_job", "name": "G", "value": "v"}
        requests: list[dict] = []
        for verb in sorted({*get_args(EventKind), "CHANGE_STATUS"}):
            if verb not in ("CHANGE_STATUS", "STATUS"):
                requests.append({"verb": verb, "payload": dict(fields)})
                continue
            for status in sorted(STATUSES):
                for target in ("st_job", "FEED^PRD"):
                    for extra in ({}, {"exit_code": 3}):
                        payload = {**fields, "job": target, "status": status, **extra}
                        requests.append({"verb": verb, "payload": payload})
        accepted: set[tuple[str, object]] = set()
        for request in requests:
            framed = server._event_for(request)
            if isinstance(framed, dict):
                assert framed["ok"] is False
                continue
            accepted.add((request["verb"], request["payload"].get("status")))
            for running in (False, True):
                oracle = Oracle(catalog)
                if running:
                    oracle.feed(Event(at=framed.at, kind="STARTJOB", payload={"job": "st_job"}))
                if framed.kind == "CLEAR_SCHEDULE_FAULT":
                    before = oracle.store.job["st_job"].model_dump()
                    admitted = Attempt(
                        index=1,
                        at=framed.at,
                        request_id="clear-proof",
                        fingerprint="clear-proof",
                        kind=framed.kind,
                        payload=framed.payload,
                        source="control",
                        expect={"job:st_job": oracle.store.revision("job:st_job")},
                    )
                    result = apply_attempt(oracle, admitted).result
                    assert result.decision == "rejected" and result.code == "schedule_not_halted"
                    assert oracle.store.job["st_job"].model_dump() == before
                else:
                    oracle.feed(framed)  # raises OracleError if framing admitted too much
        verbs = {verb for verb, _ in accepted}
        assert verbs >= JOB_EVENT_VERBS | {"SET_GLOBAL", "CHANGE_STATUS"}
        assert {status for verb, status in accepted if verb == "CHANGE_STATUS"} == (
            INJECTABLE_STATUSES
        )
    finally:
        assert engine.journal is not None
        engine.journal.close()


def _cli_fw_late_arrival(root: Path, *, restart: bool) -> None:
    import os

    jil = root / "watch.jil"
    pattern = "*.csv" if restart else "?.csv"
    jil.write_text(f"insert_job: w\njob_type: f\nwatch_file: {root / pattern}\nwatch_interval: 3\n")
    run_root = root / "run"
    sock = run_root / "control.sock"
    log = run_root / "runs/w.1/watch.jsonl"
    command_line = [
        sys.executable,
        "-c",
        "from dsl41.cli import app; app()",
        "run",
        str(jil),
        "--run-root",
        str(run_root),
        "--semantics",
        "fw-existence=stable" if restart else "fw-existence=immediate",
    ]
    children = []

    def launch():
        proc = subprocess.Popen(
            command_line, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        children.append(proc)
        return proc

    def samples():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_bytes().split(b"\n")[:-1]]

    def status():
        return _sync_control_call(sock, {"cmd": "status", "job": "w"})["jobs"]["w"]

    proc = launch()
    try:
        wait_for(lambda: _socket_accepting(sock), timeout_s=10)
        assert _sync_sendevent(sock, "STARTJOB", job="w")["ok"]
        wait_for(lambda: len(samples()) >= 2, timeout_s=10)
        assert samples()[1]["files"] == [] and status()["status"] == "RUNNING"
        (root / "a.csv").write_text("data")
        wait_for(lambda: any(r.get("files") for r in samples()), timeout_s=10)
        prefix = b""
        if restart:
            proc.send_signal(signal.SIGSTOP)

            def stopped():
                pid, state = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
                return pid == proc.pid and os.WIFSTOPPED(state)

            wait_for(stopped)
            prefix = log.read_bytes()
            assert len([r for r in samples() if r.get("files")]) == 1
            proc.kill()
            proc.wait(timeout=5)
            proc = launch()

        def succeeded():
            try:
                with socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM) as probe:
                    probe.connect(str(sock))
                return status()["status"] == "SUCCESS"
            except OSError:
                return False

        wait_for(succeeded, timeout_s=20)
        result = status()
        assert result["exit_code"] == 0 and "watching" not in result
        assert proc.poll() is None
        records = samples()
        assert log.read_bytes().startswith(prefix)
        assert sum(r["kind"] == "start" for r in records) == 1
        qualified = [r for r in records if r.get("files")]
        assert len(qualified) == 2 and qualified[0]["files"] == qualified[1]["files"]
        assert qualified[0]["files"][0]["path"] == str(root / "a.csv")
        assert len([r for r in read_journal(run_root) if r["rec"] == "dispatch"]) == 1
        proc.terminate()
        proc.wait(timeout=5)
        assert proc.returncode == 0
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            close_pipes(child)


def test_cli_fw_star_restart_after_sample(short_root: Path, cli_env) -> None:
    _cli_fw_late_arrival(short_root, restart=True)


def test_cli_fw_question_late_arrival_immediate(short_root: Path, cli_env) -> None:
    _cli_fw_late_arrival(short_root, restart=False)


def test_kill_signals_wire_v5(short_root: Path) -> None:
    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run",
            "insert_job: j\njob_type: c\ncommand: true\n",
            adapter=FakeAdapter(default=None),
        )
        try:
            read = await _control_call(
                server.path, {"cmd": "status", "v": PROTOCOL_VERSION, "job": "j"}
            )
            assert read["ok"]
            envelope = command(
                "ON_HOLD",
                {"job": "j"},
                key="job:j",
                revision=revision_in(read, "job:j"),
                baseline_id=engine.baseline_id,
            )
            assert (await _control_call(server.path, {**envelope, "v": PROTOCOL_VERSION}))[
                "decision"
            ] == "applied"
            assert engine.oracle.store.job["j"].on_hold
            wrong_verb = command(
                "ON_HOLD",
                {"job": "j", "kill_signals": [9]},
                key="job:j",
                revision=engine.oracle.store.revision("job:j"),
                baseline_id=engine.baseline_id,
            )
            answer = await _control_call(server.path, {**wrong_verb, "v": PROTOCOL_VERSION})
            assert answer["code"] == "invalid_argument" and answer["refused"]
            for value in ("invalid", [True, 9], [], [2], [2] * 64 + [9], [9]):
                read = await _control_call(
                    server.path, {"cmd": "status", "v": PROTOCOL_VERSION, "job": "j"}
                )
                envelope = command(
                    "KILLJOB",
                    {"job": "j", "kill_signals": value},
                    key="job:j",
                    revision=revision_in(read, "job:j"),
                    baseline_id=engine.baseline_id,
                )
                answer = await _control_call(server.path, {**envelope, "v": PROTOCOL_VERSION})
                if value != [9]:
                    assert answer["code"] == "invalid_argument" and answer["refused"]
                else:
                    assert answer["decision"] == "applied"
                    inputs = [r for r in read_journal(short_root / "run") if r["rec"] == "input"]
                    assert inputs[-1]["payload"] == {"job": "j", "kill_signals": [9]}
            reader, writer = await asyncio.open_unix_connection(str(server.path))
            try:
                writer.write(
                    json.dumps({"cmd": "subscribe", "v": PROTOCOL_VERSION, "since": 0}).encode()
                    + b"\n"
                )
                await writer.drain()
                assert json.loads(await reader.readline())["ok"]
                assert "rec" in json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.mark.usefixtures("cli_env")
def test_k_override_old_server_refuses_without_downgrade(short_root: Path) -> None:
    async def scenario():
        requests = []
        socket = short_root / "old.sock"

        async def answer(reader, writer):
            request = json.loads(await reader.readline())
            requests.append(request)
            body = (
                {
                    "ok": False,
                    "refused": True,
                    "code": "unsupported_version",
                    "error": "this engine speaks v3",
                }
                if request["v"] != 3
                else {
                    "ok": True,
                    "baseline_id": "old",
                    "applied_index": 0,
                    "jobs": {"j": {"state_rev": 1}},
                }
            )
            writer.write(json.dumps(body).encode() + b"\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(answer, path=str(socket))
        try:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "dsl41",
                "sendevent",
                "KILLJOB",
                "-J",
                "j",
                "-k",
                "9",
                "--socket",
                str(socket),
                "--expect",
                "1",
                "--baseline",
                "old",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output, _ = await child.communicate()
            assert child.returncode == 2 and b"this engine speaks v3" in output
            # The v5 pinned read meets the older engine's refusal before a mutation (DL-498).
            assert len(requests) == 1
            assert requests[0]["cmd"] == "status" and requests[0]["v"] == PROTOCOL_VERSION
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_reload_access_versions_and_source_refusal(short_root: Path):
    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        try:
            for verb in ("reread", "update"):
                old = await _control_call(server.path, {"v": 3, "cmd": verb})
                assert old["code"] == "unsupported_version"
                assert "v3 is retired (DL-498)" in old["error"]
                fields = (
                    {}
                    if verb == "reread"
                    else {"baseline_id": engine.baseline_id, "request_id": "no-source"}
                )
                answer = await _control_call(server.path, {"v": 5, "cmd": verb, **fields})
                assert answer["refused"] and "fresh run root" in answer["error"]
                assert "without a main config" in answer["error"]
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


def test_reload_worker_context_output_and_findings(short_root: Path, monkeypatch):
    from test_main_config import estate_file, config_file
    from dsl41 import main_config as main

    path = estate_file(short_root)
    initial = main.prepare(path)
    (short_root / "json.py").write_text("raise AssertionError('startup shadow import')\n")
    (short_root / "sibling.py").write_text("COMMAND = 'echo worker'\n")
    (short_root / "author.py").write_text(
        "import os, sys\nfrom pathlib import Path\nfrom sibling import COMMAND\n"
        "from dsl41.dsl import CatalogBuilder\n"
        "print('noise', flush=True)\nsys.stderr.write('noise\\n')\n"
        "assert os.environ['DSL41_WORKER_TEST'] == 'startup'\n"
        f"assert Path.cwd() == Path({str(short_root.resolve())!r})\n"
        "def estate():\n c=CatalogBuilder()\n c.job('P',command=COMMAND,machine='localhost')\n return c\n"
    )
    config_file(short_root, include=["*.jil", "author.py"])

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: true\nmachine: localhost\n"
        )
        engine.launch_settings = dict(initial.metadata["launch"])
        engine.source_capture = main.encoded_parts(initial)
        engine.reread_source = str(path)
        engine.startup_cwd = short_root
        engine.startup_env["DSL41_WORKER_TEST"] = "startup"
        try:
            answer = await _control_call(server.path, {"v": 5, "cmd": "reread"})
            assert answer["ok"], answer
            assert answer["preview"]["added"] == ["P"]
            # the read is staged: its plan is the one directory under plans/ (DL-569)
            staged = answer["staged_read"]["name"]
            assert [p.name for p in (short_root / "run" / "plans").iterdir()] == [
                engine.update.staged.token
            ]
            assert staged == engine.update.staged.token[:12]
            assert "noise" not in json.dumps(answer)
            assert engine.config_rev == 1
            config_file(short_root, lint='refuse = "warn"\n')
            (short_root / "a.jil").write_text(
                "insert_job: A\njob_type: c\ncommand: true\nmachine: localhost\ncondition: s(MISSING)\n"
            )
            report = await _control_call(server.path, {"v": 5, "cmd": "reread"})
            assert report["ok"] and any(
                "L001" in item for item in report["preview"]["lint_messages"]
            )
            # a candidate the lint policy refuses stages nothing (DL-569)
            assert report["staged_read"] is None and engine.update.staged is None
            refused = await _control_call(
                server.path,
                {"v": 5, "cmd": "update", "request_id": "lint", "baseline_id": engine.baseline_id},
            )
            assert not refused["ok"] and "L001" in refused["error"]
            assert engine.update.staged is None and engine.config_rev == 1
            (short_root / "a.jil").write_text("broken jil")
            failed = await _control_call(server.path, {"v": 5, "cmd": "reread"})
            assert not failed["ok"] and "error" in failed
            assert engine.update.staged is None
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.fixture
def worker_stderr_fds(monkeypatch):
    from dsl41 import runner_control

    capture = runner_control._worker_stderr
    pipe = os.pipe
    outcomes = []

    @contextlib.asynccontextmanager
    async def tracked_capture():
        pairs = []

        def record_pipe():
            pair = pipe()
            pairs.append(pair)
            return pair

        with monkeypatch.context() as patch:
            patch.setattr(os, "pipe", record_pipe)
            try:
                async with capture() as captured:
                    patch.undo()
                    yield captured
            finally:
                for pair in pairs:
                    closed = []
                    for fd in pair:
                        try:
                            os.fstat(fd)
                        except OSError as exc:
                            closed.append(exc.errno)
                        else:
                            closed.append(None)
                    outcomes.append(tuple(closed))

    monkeypatch.setattr(runner_control, "_worker_stderr", tracked_capture)
    return outcomes


def _assert_worker_stderr_closed(outcomes):
    assert outcomes
    for outcome in outcomes:
        assert outcome == (errno.EBADF, errno.EBADF)


def test_worker_stderr_callback_and_pending_tail(monkeypatch, worker_stderr_fds):
    from dsl41 import runner_control

    async def scenario():
        loop = asyncio.get_running_loop()
        add_reader = loop.add_reader
        callbacks = []

        def register(fd, callback):
            callbacks.append(callback)
            add_reader(fd, callback)

        monkeypatch.setattr(loop, "add_reader", register)
        async with runner_control._worker_stderr() as (write_fd, detail):
            assert detail() == ""
            for _ in range(2):
                assert os.write(write_fd, b"x" * 4096) == 4096
                callbacks[0]()
            assert detail() == "x" * 8192
            assert os.write(write_fd, b"\xff") == 1
            assert detail() == ("[stderr truncated; last 8192 bytes]\n" + "x" * 8191 + "\ufffd")
        _assert_worker_stderr_closed(worker_stderr_fds)

    asyncio.run(scenario())


@pytest.mark.parametrize("cmd", ["reread", "update"])
def test_reload_worker_pipe_exhaustion_is_refused(short_root: Path, monkeypatch, cmd):
    def exhausted_pipe():
        raise OSError(errno.EMFILE, "synthetic fd exhaustion")

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(os, "pipe", exhausted_pipe)
                answer = await _control_call(
                    server.path,
                    {"v": 5, "cmd": cmd}
                    | (
                        {"baseline_id": engine.baseline_id, "request_id": "exhausted"}
                        if cmd == "update"
                        else {}
                    ),
                )
            assert answer["ok"] is False and answer["refused"] is True
            assert answer["code"] == "engine_error"
            assert answer["error"] == (
                "preparation failed: OSError: [Errno 24] synthetic fd exhaustion"
            )
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.mark.parametrize("ignore_term", [False, True])
def test_reload_worker_deadline_and_cancellation(
    short_root: Path, monkeypatch, ignore_term, worker_stderr_fds
):
    """A blocked result cannot block status; deadline and cancellation kill and reap."""
    spawn, timeout = asyncio.create_subprocess_exec, asyncio.timeout
    ready = asyncio.Queue()
    deadlines = []

    def controlled_timeout(delay):
        deadline = timeout(None)
        deadlines.append(deadline)
        return deadline

    async def blocked(*args, **kwargs):
        assert args[:4] == (sys.executable, "-P", "-m", "dsl41.reread_worker")
        child = await spawn(
            sys.executable,
            "-c",
            "import signal; "
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
            + "print('ready',flush=True); signal.pause()",
            **kwargs,
        )
        assert await child.stdout.readline() == b"ready\n"
        ready.put_nowait(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", blocked)
    monkeypatch.setattr(asyncio, "timeout", controlled_timeout)

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        server.WORKER_GRACE_S = 0.02 if ignore_term else 30.0
        try:
            async with timeout(30):
                task = asyncio.create_task(server._prepare_reload(update=False))
                child = await ready.get()
                while not child.stdin.is_closing():
                    await asyncio.sleep(0)
                # The result is blocked after readiness; expire the preparation deadline.
                deadlines[0].reschedule(asyncio.get_running_loop().time())
                result = await task
                assert result["code"] == "engine_error" and "TimeoutError" in result["error"]
                assert child.returncode == -(signal.SIGKILL if ignore_term else signal.SIGTERM)
                _assert_worker_stderr_closed(worker_stderr_fds)
                task = asyncio.create_task(server._prepare_reload(update=False))
                child = await ready.get()
                while not child.stdin.is_closing():
                    await asyncio.sleep(0)
                assert (await _control_call(server.path, {"cmd": "status"}))["ok"]
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert child.returncode == -(signal.SIGKILL if ignore_term else signal.SIGTERM)
                _assert_worker_stderr_closed(worker_stderr_fds)
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.mark.parametrize("cmd", ["reread", "update"])
@pytest.mark.parametrize("output", ["message", "flood", "worker_exit", "early_exit"])
def test_reload_worker_stderr_failure_detail(
    short_root: Path, monkeypatch, cmd, output, worker_stderr_fds
):
    spawn = asyncio.create_subprocess_exec
    children = []
    message = b"synthetic failure\nsecond line: \xff\x00\n"
    flood = b"discarded prefix\n" + b"x" * (2 * 1024 * 1024) + b"\nlast failure\n"

    async def replacement(*args, **kwargs):
        if output == "early_exit":
            script = "import os; os.write(2, b'early import failure\\n'); os._exit(7)"
        elif output == "worker_exit":
            script = (
                "import os\nfrom dsl41 import reread_worker as worker\n"
                "def fail(request):\n os.write(2, b'worker failure detail\\n')\n os._exit(7)\n"
                "worker.run = fail\nworker.main()\n"
            )
        else:
            payload = "b'x' * (2 * 1024 * 1024)" if output == "flood" else repr(message)
            if output == "flood":
                payload = f"b'discarded prefix\\n' + {payload} + b'\\nlast failure\\n'"
            script = (
                f"import sys; sys.stdin.readline(); sys.stderr.buffer.write({payload}); "
                "sys.stderr.buffer.flush(); raise SystemExit(7)"
            )
        child = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(child)
        if output == "early_exit":
            await child.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", replacement)

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        try:
            async with asyncio.timeout(30):
                answer = await _control_call(
                    server.path,
                    {"v": 5, "cmd": cmd}
                    | (
                        {"baseline_id": engine.baseline_id, "request_id": "stderr"}
                        if cmd == "update"
                        else {}
                    ),
                )
            assert not answer["ok"] and answer["refused"] and answer["code"] == "engine_error"
            if output == "early_exit":
                assert "early import failure\n" in answer["error"]
            elif output == "flood":
                assert answer["error"] == (
                    "preparation worker exited 7: [stderr truncated; last 8192 bytes]\n"
                    + flood[-8192:].decode()
                )
            else:
                detail = (
                    "worker failure detail\n"
                    if output == "worker_exit"
                    else message.decode("utf-8", errors="replace")
                )
                assert answer["error"] == "preparation worker exited 7: " + detail
            assert all(child.returncode == 7 for child in children)
            _assert_worker_stderr_closed(worker_stderr_fds)
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": True, "live_rev": 1, "preview": {"added": []}},
        {"ok": False, "code": "invalid_argument", "error": "synthetic refusal", "refused": True},
    ],
)
def test_reload_worker_stderr_preserves_normal_answers(
    short_root: Path, monkeypatch, answer, worker_stderr_fds
):
    spawn = asyncio.create_subprocess_exec

    async def replacement(*args, **kwargs):
        return await spawn(
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline(); sys.stderr.write('incidental noise\\n'); "
            f"print({json.dumps(answer)!r})",
            **kwargs,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", replacement)

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        try:
            assert await server._prepare_reload(update=False) == answer
            _assert_worker_stderr_closed(worker_stderr_fds)
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


def test_reload_worker_grandchild_holds_stderr(short_root: Path, monkeypatch, worker_stderr_fds):
    from conftest import _PRCTL

    spawn = asyncio.create_subprocess_exec
    children = []

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        if sys.platform.startswith("linux"):
            assert _PRCTL is not None and _PRCTL(36, 1, 0, 0, 0) == 0
        ready_r, ready_w = os.pipe()
        release_r, release_w = os.pipe()
        grandchild = None
        with (
            os.fdopen(ready_r, "rb") as ready_input,
            os.fdopen(ready_w, "wb") as ready_output,
            os.fdopen(release_r, "rb") as release_input,
            os.fdopen(release_w, "wb", buffering=0) as release_output,
        ):
            reader = asyncio.StreamReader()
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), ready_input
            )

            async def replacement(*args, **kwargs):
                script = (
                    "import os, sys\nsys.stdin.readline()\npid = os.fork()\n"
                    "if pid == 0:\n"
                    " os.close(1)\n"
                    f" os.write({ready_w}, str(os.getpid()).encode() + b'\\n')\n"
                    f" os.read({release_r}, 1)\n"
                    " os._exit(0)\n"
                    "os.write(2, b'parent failure\\n')\nos._exit(7)\n"
                )
                child = await spawn(
                    sys.executable, "-c", script, pass_fds=(ready_w, release_r), **kwargs
                )
                children.append(child)
                ready_output.close()
                release_input.close()
                return child

            monkeypatch.setattr(asyncio, "create_subprocess_exec", replacement)
            task = asyncio.create_task(server._prepare_reload(update=False))
            try:
                async with asyncio.timeout(30):
                    grandchild = int(await reader.readline())
                    answer = await task
                    assert answer["error"] == "preparation worker exited 7: parent failure\n"
                    assert children[0].returncode == 7
                    os.kill(grandchild, 0)
                    _assert_worker_stderr_closed(worker_stderr_fds)
            finally:
                release_output.close()
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                if grandchild is not None:
                    await reader.read()
                    if sys.platform.startswith("linux"):
                        assert (await asyncio.to_thread(os.waitpid, grandchild, 0))[1] == 0
                transport.close()
                await _teardown(engine, server, loop)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["exit", "refused", "exception"])
def test_reread_worker_main_keeps_stderr(failure):
    script = (
        "import os, sys\nfrom dsl41 import reread_worker as worker\n"
        "def run(request):\n"
        " os.write(1, b'incidental stdout\\n')\n"
        " os.write(2, b'worker stderr\\n')\n"
        + {
            "exit": " os._exit(7)\n",
            "refused": " raise worker.RereadRefused(['synthetic refusal'])\n",
            "exception": " raise RuntimeError('synthetic exception')\n",
        }[failure]
        + "worker.run = run\nworker.main()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], input=b"{}\n", capture_output=True, timeout=30
    )
    assert result.stderr == b"worker stderr\n"
    if failure == "exit":
        assert result.returncode == 7 and result.stdout == b""
    else:
        assert result.returncode == 0 and result.stdout.count(b"\n") == 1
        assert json.loads(result.stdout) == {
            "ok": False,
            "code": "invalid_argument" if failure == "refused" else "engine_error",
            "error": "synthetic refusal" if failure == "refused" else "synthetic exception",
        }


def test_update_preparation_has_one_slot_and_exact_retry(short_root: Path, monkeypatch):
    from dsl41.runner_update import UpdateAnswer

    entered, release = asyncio.Event(), asyncio.Event()
    preparations = []

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )

        async def prepare(*, update, plan=None):
            preparations.append(update)
            entered.set()
            await release.wait()
            return {"ok": True, "token": "synthetic", "live_rev": 1}

        async def submit(request):
            return UpdateAnswer(Admitted(request.token, (), frozenset()), application={"rev": 2})

        monkeypatch.setattr(server, "_prepare_reload", prepare)
        monkeypatch.setattr(
            engine, "request_update", lambda request: asyncio.create_task(submit(request))
        )
        request = {
            "v": 5,
            "cmd": "update",
            "baseline_id": engine.baseline_id,
            "request_id": "one",
            "claimed_actor": "operator",
        }
        first = asyncio.create_task(server._update(request))
        try:
            await entered.wait()
            retry = asyncio.create_task(server._update({**request, "retry_only": True}))
            other = await server._update({**request, "request_id": "two"})
            assert other["code"] == "update_in_progress"
            reused = await server._update({**request, "claimed_actor": "another"})
            assert reused["code"] == "request_id_reused"
            release.set()
            assert await first == await retry
            assert preparations == [True]
            assert server._preparing_update is None
            invalid = await server._update({"v": 5, "cmd": "update"})
            assert invalid["code"] == "baseline_mismatch"
        finally:
            release.set()
            await first
            await _teardown(engine, server, loop)

    from dsl41.reload_update import Admitted

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["exit", "shape", "spawn", "graceful", "creation_cancel"])
def test_reload_worker_failures_are_framed_and_reaped(short_root: Path, monkeypatch, fault):
    spawn, timeout = asyncio.create_subprocess_exec, asyncio.timeout
    children = []
    deadlines = []
    created, release = asyncio.Event(), asyncio.Event()

    def controlled_timeout(delay):
        deadline = timeout(None)
        deadlines.append(deadline)
        return deadline

    async def replacement(*args, **kwargs):
        if fault == "spawn":
            raise OSError("synthetic worker spawn failure")
        script = {"exit": "raise SystemExit(7)", "shape": "print('[]')"}.get(
            fault, "import signal; signal.pause()"
        )
        child = await spawn(sys.executable, "-c", script, **kwargs)
        children.append(child)
        created.set()
        if fault == "creation_cancel":
            await release.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", replacement)

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        engine.reread_source = str(short_root / "dsl41.toml")
        if fault == "graceful":
            monkeypatch.setattr(asyncio, "timeout", controlled_timeout)
            server.WORKER_GRACE_S = 30.0
        try:
            task = asyncio.create_task(server._prepare_reload(update=False))
            if fault == "graceful":
                await created.wait()
                while not children[0].stdin.is_closing():
                    await asyncio.sleep(0)
                deadlines[0].reschedule(asyncio.get_running_loop().time())
            if fault == "creation_cancel":
                await created.wait()
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                answer = await task
                assert answer["code"] == "engine_error" and answer["refused"]
                detail = {
                    "exit": "exited 7",
                    "shape": "invalid preparation result",
                    "spawn": "synthetic worker spawn failure",
                    "graceful": "TimeoutError",
                }[fault]
                assert detail in answer["error"]
            assert all(child.returncode is not None for child in children)
        finally:
            release.set()
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


def test_update_decision_timeout_and_preparation_cancellation(short_root: Path, monkeypatch):
    from dsl41.reload_update import Admitted, Refused
    from dsl41.runner_update import UpdateAnswer

    async def scenario():
        engine, server, loop = await _serve(
            short_root / "run", "insert_job: A\njob_type: c\ncommand: x\nmachine: localhost\n"
        )
        pending = asyncio.get_running_loop().create_future()
        request = {
            "v": 5,
            "cmd": "update",
            "baseline_id": engine.baseline_id,
            "request_id": "pending",
        }

        async def prepare(*, update, plan=None):
            return {"ok": True, "token": "internal", "live_rev": 1}

        monkeypatch.setattr(server, "_prepare_reload", prepare)
        monkeypatch.setattr(engine, "request_update", lambda request: pending)
        server.DECISION_TIMEOUT_S = 0
        try:
            timed_out = await server._update(request)
            assert timed_out["code"] == "decision_timeout" and "refused" not in timed_out
            assert not pending.cancelled()
            pending.set_result(
                UpdateAnswer(Admitted("internal", (), frozenset()), application={"rev": 2})
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert server._preparing_update is None
            for code in ("stale_plan", "update_in_progress"):
                reply = await server._update_answer(
                    UpdateAnswer(Refused("internal", code, ("internal",))), "x", False
                )
                assert reply["refused"] and reply["code"] == code and "token" not in reply
                if code == "update_in_progress":
                    assert reply["names"] == []
                else:
                    assert "run update again" in reply["error"]
                    assert "reread" not in reply["error"]
            gate = asyncio.Event()

            async def blocked(*, update, plan=None):
                gate.set()
                await asyncio.Future()

            monkeypatch.setattr(server, "_prepare_reload", blocked)
            task = asyncio.create_task(server._update({**request, "request_id": "cancel"}))
            await gate.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0)
            assert server._preparing_update is None
            bad = await server._reread({"cmd": "reread", "source": "/client/path"})
            assert bad["code"] == "invalid_argument"
            bad = await server._reread({"cmd": "reread", "claimed_actor": 7})
            assert bad["code"] == "invalid_argument"
        finally:
            await _teardown(engine, server, loop)

    asyncio.run(scenario())


def test_dl541_status_carries_engine_now_under_a_real_and_a_virtual_clock(short_root: Path) -> None:
    """`engine_now` is the engine's present time, naive UTC, written as an entry's `at` is;
    a virtual clock at its minimum answers it too."""
    text = "insert_job: en_job\njob_type: c\ncommand: x\nmachine: m1\n"

    async def scenario() -> None:
        engine, server, loop_task = await _serve(short_root / "real", text)
        try:
            before = RealClock().now()
            answer = await _control_call(server.path, {"cmd": "status"})
            after = RealClock().now()
        finally:
            await _teardown(engine, server, loop_task)
        now = datetime.fromisoformat(answer["engine_now"])
        assert now.tzinfo is None and before <= now <= after
        assert answer["engine_now"] == now.isoformat()

        root = short_root / "virtual"
        engine = start_run(
            lower_source(text), root, clock=VirtualClock(), adapters={"CMD": FakeAdapter()}
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        try:
            answer = await _control_call(server.path, {"cmd": "status"})
        finally:
            await server.close()
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()
        assert answer["ok"] and answer["engine_now"] == datetime.min.isoformat()
        assert "clock_hold" not in answer

        # an offset-aware virtual clock: naive UTC, as a stored entry's `at` is written
        root = short_root / "aware"
        aware = datetime(2026, 7, 1, 10, tzinfo=timezone(timedelta(hours=2)))
        engine = start_run(
            lower_source(text),
            root,
            clock=VirtualClock(start=aware),
            adapters={"CMD": FakeAdapter()},
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        try:
            answer = await _control_call(server.path, {"cmd": "status"})
        finally:
            await server.close()
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()
        assert answer["engine_now"] == "2026-07-01T08:00:00"

    asyncio.run(scenario())
