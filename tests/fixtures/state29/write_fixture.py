"""Write the state-29 run roots of this folder (DL-601). No test imports or runs this file.

It runs under commit `61f30a8`, the last commit whose engine writes state 29, in a checkout
of that commit with its own environment; `README.md` gives the commands. It imports that
commit's engine and three of its test modules' process stand-ins, and writes into an empty
directory given as its argument:

- `virtual/`: a main-config estate and its root `run`, written on a virtual clock that starts
  at 2026-07-01 08:00 UTC.
- `real/`: a one-job JIL file and its root `run`, written by that commit's own `dsl41 run` on
  the real clock and stopped by SIGTERM.

Each root's `engine.db` is then written as `engine.sql`, an SQL dump, and removed. The host
name each root records is `fixture-host`, and the boot id a stand-in records is fixed.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HOST = "fixture-host"
BOOT_ID = "00000000-0000-4000-8000-000000000029"
T0 = datetime(2026, 7, 1, 8, 0)

CONFIG = """format_version = 1

[engine]
run_root = "/srv/dsl41-fixture/run"
machine_policy = "local-eligible"

[estate]
include = ["*.jil"]
properties = []
non_idempotent = "non-idempotent.toml"

[lint]
"""

WATCHED = "/srv/dsl41-fixture/incoming/never.dat"


def virtual_jil(j_command: str, w_interval: int) -> str:
    """The virtual root's estate. `tick_a` starts at the stop's instant and `tick_b` after it;
    `w` is a scheduled file watch and `v` a manual one; `m` is a manual command; `j` and `k`
    are manual commands whose stops hold the drain open while the update applies."""
    return f"""insert_job: tick_a
job_type: c
command: true
date_conditions: 1
days_of_week: all
start_times: "08:20"

insert_job: tick_b
job_type: c
command: true
date_conditions: 1
days_of_week: all
start_times: "08:40"

insert_job: w
job_type: f
watch_file: {WATCHED}
watch_interval: {w_interval}
date_conditions: 1
days_of_week: all
start_times: "08:15"

insert_job: v
job_type: f
watch_file: {WATCHED}
watch_interval: 60

insert_job: m
job_type: c
command: true

insert_job: j
job_type: c
command: {j_command}

insert_job: k
job_type: c
command: sleep 30
"""


REAL_JIL = "insert_job: idle\njob_type: c\ncommand: true\n"


def _pin_identity() -> None:
    socket.gethostname = lambda: HOST  # type: ignore[assignment]


async def _virtual(parent: Path) -> None:
    import pytest
    from test_engine_stops_cookie import PGID, _Procs
    from test_update_owned_processes import _observed, _stopping
    from test_update_settlement import SIGNALED

    from dsl41 import main_config as main
    from dsl41 import runner_procid
    from dsl41.oracle_state import Event
    from dsl41.reload_plan import reread
    from dsl41.runner_admission import Envelope
    from dsl41.runner_adapters import FakeAdapter, FileWatcherAdapter
    from dsl41.runner_clock import VirtualClock
    from dsl41.runner_config import EngineSettings
    from dsl41.runner_startup import start_run, wire_from_profile
    from dsl41.runner_update import UpdateRequest

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(runner_procid, "current_boot_id", lambda: BOOT_ID)
    _Procs(monkeypatch)
    estate_dir = parent / "estate"
    estate_dir.mkdir()
    (estate_dir / "dsl41.toml").write_text(CONFIG)
    (estate_dir / "non-idempotent.toml").write_text("")
    (estate_dir / "jobs.jil").write_text(virtual_jil("sleep 30", 60))
    estate = main.prepare(estate_dir / "dsl41.toml")
    profile = main.profile_of(estate)
    engine = start_run(
        estate.catalog,
        Path("run"),
        source_capture=main.encoded_parts(estate),
        launched=profile,
        clock=VirtualClock(start=T0),
        scheduler=wire_from_profile(estate.catalog, profile, start=T0).scheduler,
        adapters={"CMD": FakeAdapter(park={"j", "k"}), "FW": FileWatcherAdapter()},
        settings=EngineSettings(grace_term_s=0.05, grace_kill_s=0.1),
    )

    async def sendevent(at: datetime, kind: str, job: str, request_id: str) -> None:
        await engine.run_until_quiescent(at)
        expect = {f"job:{job}": engine.oracle.store.revision(f"job:{job}")}
        envelope = Envelope(request_id=request_id, expect=expect, claimed_actor="operator")
        decided = engine.submit(Event(at=at, kind=kind, payload={"job": job}), envelope)
        await engine.run_until_quiescent(at)
        await decided

    try:
        await sendevent(T0 + timedelta(minutes=5), "ON_HOLD", "m", "hold-m")
        await sendevent(T0 + timedelta(minutes=6), "OFF_HOLD", "m", "release-m")
        await sendevent(T0 + timedelta(minutes=10), "FORCE_STARTJOB", "v", "force-v")
        await sendevent(T0 + timedelta(minutes=18), "FORCE_STARTJOB", "j", "force-j")
        await sendevent(T0 + timedelta(minutes=18), "FORCE_STARTJOB", "k", "force-k")
        attempt, wrapper = _observed(engine, "j", PGID)
        other, other_wrapper = _observed(engine, "k", PGID + 1)
        assert wrapper is not None and other_wrapper is not None
        await engine.run_until_quiescent(T0 + timedelta(minutes=20))
        (estate_dir / "jobs.jil").write_text(virtual_jil("sleep 31", 90))
        token = reread(
            engine.update.live(),
            Path("run") / "plans",
            candidate=main.prepare(estate_dir / "dsl41.toml"),
        ).token
        answer = engine.request_update(UpdateRequest(token, 1, engine.baseline_id, "update-1"))
        await engine.run_until_quiescent(engine.clock.now())
        assert answer.result().decision is not None, answer.result()
        await _stopping(engine, attempt)
        stop = engine.request_stop()
        await engine.run_until_quiescent(engine.clock.now())
        await _stopping(engine, other)
        assert stop.result() == "DRAINING"
        engine.attempts.status_recorded(attempt, SIGNALED)
        wrapper.cancel()
        await engine.run_until_quiescent(engine.clock.now())
        assert (engine.lifecycle.state, engine.config_rev) == ("DRAINING", 2)
        other_wrapper.cancel()
        await engine.run_until_quiescent(engine.clock.now())
        engine.attempts.status_recorded(other, SIGNALED)
        await engine.run_until_quiescent(engine.clock.now())
        assert (engine.lifecycle.state, engine.leaving_record) == ("STOPPED", "clean_shutdown")
    finally:
        engine.stops.cancel_all()
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        monkeypatch.undo()


def _real(parent: Path) -> None:
    """`dsl41 run` of this commit on the real clock, stopped by SIGTERM once it runs."""
    (parent / "estate.jil").write_text(REAL_JIL)
    launcher = (
        "import socket, sys\n"
        f"socket.gethostname = lambda: {HOST!r}\n"
        "from dsl41.cli import app\n"
        "sys.argv[0] = 'dsl41'\n"
        "app()\n"
    )
    command = [sys.executable, "-c", launcher, "run", "estate.jil", "--run-root", "run"]
    command += ["--as-machine", HOST]
    process = subprocess.Popen(
        command, cwd=parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    deadline = time.monotonic() + 60
    store = parent / "run" / "engine.db"
    while not _running(store):
        assert process.poll() is None, process.stdout.read() if process.stdout else ""
        assert time.monotonic() < deadline, "the engine never ran"
        time.sleep(0.2)
    process.send_signal(signal.SIGTERM)
    output, _ = process.communicate(timeout=60)
    assert process.returncode == 0, output


def _running(store: Path) -> bool:
    """Whether the store holds the start's `engine started` record."""
    if not store.exists():
        return False
    try:
        with sqlite3.connect(f"file:{store}?mode=ro", uri=True) as db:
            found = db.execute("select count(*) from journal where kind = 'engine'").fetchone()
    except sqlite3.Error:
        return False
    return bool(found[0])


def _dump(root: Path) -> None:
    """`engine.db` as `engine.sql`, then the database and its sidecars removed."""
    store = root / "engine.db"
    with sqlite3.connect(store) as db:
        db.execute("pragma wal_checkpoint(truncate)")
        text = "\n".join(db.iterdump()) + "\n"
    db.close()
    (root / "engine.sql").write_text(text)
    for suffix in ("", "-wal", "-shm"):
        store.with_name(store.name + suffix).unlink(missing_ok=True)


def main(out: Path) -> None:
    import dsl41

    _pin_identity()
    sys.path.insert(0, str(Path(dsl41.__file__).parents[2] / "tests"))
    for name in ("virtual", "real"):
        (out / name).mkdir(parents=True)
    os.chdir(out / "virtual")
    asyncio.run(_virtual(out / "virtual"))
    _dump(out / "virtual" / "run")
    os.chdir(out / "real")
    _real(out / "real")
    _dump(out / "real" / "run")


if __name__ == "__main__":
    main(Path(sys.argv[1]).absolute())
