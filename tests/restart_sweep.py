"""The restart sweep: a real engine process ended at every journal append of a scripted scenario,
restarted on the same run root, and checked against invariants at every such point (DL-425,
DL-426, DL-433).

A scenario is a JIL catalog of gated commands and a script of steps. The reference run executes
the script with no fault. A crash run arms a fault in the first engine process: `before N` ends it
with SIGKILL on entry to its Nth `Journal.append` call, `after N` once that call has committed and
before it returns. One call is one transaction and may hold several records; genesis counts.

After the death the driver ends what the systemd unit would end (`KillMode=control-group`). A
session stands for the unit's control group: each engine process is started as a session leader,
and every wrapper leaves that session for its own (wrapper protocol, duty 1), so the unit here is
the engine's session plus the session of every wrapper it started, as `spawn.json` and the dying
engine's list of its children name them. A process that left these sessions is not reached.

The unit can act in two orders, and this module models one, `wrappers-first` (`UNIT_ORDER`): the
wrappers act on the lost lifeline and record it before the unit's TERM reaches their commands;
then every process still in those sessions gets TERM, then CONT, a bounded wait, then KILL. That
is not the unit's only behaviour. Under `KillMode=control-group` systemd sends TERM to the whole
group at once after the main process fails, so a command can die of that TERM before its
wrapper acts: the wrapper sees the exit, finds the lifeline lost, and records `parent lost`
with the command's end inside `observed`, and the restart runs the attempt again (DL-503).
This module sweeps `wrappers-first` only.

The death before the first append leaves a store with no journal record. Its successor is
refused by name, writes nothing and leaves no process (`refused`, DL-504); no script follows.

A successor (`resume_run`) then opens the same root, with a clock past every timer the scenario
arms, and the driver finishes the script: an event whose answer was lost is sent again with the
same envelope, and every gate is released by the scenario's codes until the store is quiescent.
The invariants (`check_invariants`) are functions of the final store, the spool and the
witness log; the final state each scenario must reach is declared in the scenario from the rules,
and no expected output is written per crash point. I7 counts any pending record closed by a
discharge, or plan step with a done mark, as a kept start, and does not check that the
supersession it records was due. I6 cannot see a lost attempt overlap its replacement, because
the unit's kill ends the lost attempt's processes before the successor opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_live_engine_branches import _Client

from dsl41 import runner_procid
from dsl41.canon import decode
from dsl41.ir import lower_source
from dsl41.runner_clock import RealClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_control import ControlClientError, roundtrip
from dsl41.runner_journal import STORE_NAME, Journal

LINUX = sys.platform.startswith("linux")
#: the one order of the unit's kill this module sweeps (module docstring; DL-503 rules the other)
UNIT_ORDER = "wrappers-first"
#: crash points one scenario runs at once, independent of xdist
CONCURRENCY = int(os.environ.get("DSL41_SWEEP_JOBS", "4"))
#: the bound on every wait for the engine, its commands or its records
BOUND_S = 60.0
#: how often a wait reads the store, the gates and the processes again: concurrent points share
#: the machine's CPUs, so a faster poll slows the engines it waits on
POLL_S = 0.05
#: the wrapper's grace on lifeline EOF: TERM, this, then KILL of the command's group
WRAPPER_GRACE_S = 1.0
#: the start-up function's TERM to KILL, far longer than a scenario: the unit's kill leaves
#: nothing carrying the run root's marker, so no start waits on it (DL-580)
SETTINGS = EngineSettings(
    grace_term_s=30.0,
    grace_kill_s=0.5,
    # H9: no snapshot and no prune while a scenario runs
    snapshot_interval_s=1e9,
    retention_days=36500,
)
#: the unit's stop timeout stands in for systemd's TimeoutStopSec, bounded for a test
UNIT_STOP_S = 2.0

BEGINNING = datetime(2026, 7, 1)
LATER = BEGINNING + timedelta(minutes=2)

TESTS = Path(__file__).resolve().parent


# ------------------------------------------------------------------ the store, read only


def rows(store: Path) -> list[tuple[int, str, dict[str, Any]]]:
    """Every journal row of `store` (a run root or an `engine.db`): seq, kind and payload. The
    connection is read only, so it never checkpoints the WAL a crash left, nor deletes it."""
    path = store if store.name == STORE_NAME else store / STORE_NAME
    if not path.exists():
        return []
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        found = db.execute("SELECT seq, kind, payload FROM journal ORDER BY seq").fetchall()
    out = []
    for seq, kind, payload in found:
        body = decode(payload)
        assert isinstance(body, dict)
        out.append((int(seq), str(kind), body))
    return out


# ------------------------------------------------------------------ the gated command

GATE = r"""
import fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

directory = Path(sys.argv[1])
leftover = sys.argv[2] == "leftover"
sys.path.insert(0, sys.argv[3])  # the stdlib-only sibling the wrapper imports too
from runner_procid import proc_start_token
job, run, ordinal = os.environ["DSL41_JOB"], os.environ["DSL41_RUN_NUMBER"], os.environ["DSL41_ATTEMPT"]
name = f"{job}.{run}.{ordinal}" + (".leftover" if leftover else "")
gates = directory / "gates"


def witness(line):
    fd = os.open(directory / "witness.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


def acknowledge():
    body = {"job": job, "run": int(run), "ordinal": int(ordinal), "pid": os.getpid(),
            "token": proc_start_token(os.getpid()), "leftover": leftover,
            "run_id": os.environ.get("DSL41_COOKIE", "").rpartition(".")[2]}
    temporary = gates / (name + ".tmp")
    temporary.write_text(json.dumps(body))
    os.rename(temporary, gates / (name + ".ack"))


witness(f"start {name} {os.getpid()}")
behaviour = json.loads((directory / "behaviour.json").read_text())
if leftover or job in behaviour.get("_stubborn", []):
    # the first rung of a stop: TERM for a drain or an update, INT for KILLJOB's (2, 9)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
if not leftover:
    # I6: one lock per attempt's command, not shared with its leftover, which may run beside
    # the job's next attempt (DL-576); the kernel drops the lock when the command is gone,
    # whatever ended it
    lock = os.open(directory / "locks" / job, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        witness(f"overlap {name} {os.getpid()}")
    leaves = behaviour.get(job, [])
    if f"{run}.{ordinal}" in leaves or f"{run}.*" in leaves:
        subprocess.Popen(
            [sys.executable, __file__, str(directory), "leftover", sys.argv[3]]
        )
        while not (gates / (name + ".leftover.ack")).exists():
            time.sleep(0.005)
acknowledge()
release = gates / (name + ".go")
while not release.exists():
    time.sleep(0.005)
code = int(release.read_text() or "0")
witness(f"exit {name} {os.getpid()} {code}")
sys.exit(code)
"""


def gate_command(directory: Path) -> str:
    """The JIL command of a gated job: the shell execs the gate, so the gate leads its group."""
    procid = Path(runner_procid.__file__).parent
    return f"exec {sys.executable} {directory / 'gate.py'} {directory} leader {procid}"


# ------------------------------------------------------------------ the engine process


@dataclass(frozen=True)
class Fault:
    """The swept death: in engine process `incarnation` of the history (1 is genesis), at its
    `n`th append call, `before` it or `after` it commits."""

    position: str  # "before" or "after"
    n: int
    incarnation: int = 1

    def __str__(self) -> str:
        return f"e{self.incarnation}-{self.position}-{self.n}"


@dataclass(frozen=True)
class Seen:
    """A record the script clock waits for: its kind and the body fields it must hold, a dotted
    name reaching into a mapping (`payload.job`)."""

    record: str
    fields: tuple[tuple[str, Any], ...] = ()


def seen(record: str, **fields: Any) -> Seen:
    return Seen(record, tuple(sorted(fields.items())))


def _field(body: Mapping[str, Any], name: str) -> Any:
    value: Any = body
    for part in name.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def clock_moved(clock: Iterable[Seen], journal: list[tuple[int, str, dict[str, Any]]]) -> bool:
    """Whether every record of `clock` is in `journal`: the script clock then stands at LATER."""
    return all(
        any(
            kind == want.record and all(_field(body, f) == v for f, v in want.fields)
            for _, kind, body in journal
        )
        for want in clock
    )


class _ScriptClock(RealClock):
    """The real clock when `clock` is empty; else a clock that stands at BEGINNING until the
    store holds every record `clock` names and at LATER from then on: the latency between an
    admission and its dispatch, a deadline passed while the engine drains, a restart past every
    timer the scenario arms (DL-491)."""

    def __init__(self, root: Path, clock: tuple[Seen, ...]) -> None:
        super().__init__()
        self.root = root
        self.clock = clock
        self.moved = False

    def now(self) -> datetime:
        if not self.clock:
            return super().now()
        if not self.moved:
            self.moved = clock_moved(self.clock, rows(self.root))
        return LATER if self.moved else BEGINNING


def _children() -> dict[int, str]:
    """This process's wrappers with their start tokens: a child of this engine is this run's."""
    listing = subprocess.Popen(
        ["ps", "-axww", "-o", "pid=,ppid=,command="], stdout=subprocess.PIPE, text=True
    )
    out, _ = listing.communicate(timeout=10)
    me, found = os.getpid(), {}
    for line in out.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3:
            continue
        pid, ppid, command = fields
        if int(ppid) == me and int(pid) != listing.pid and "runner_wrapper" in command:
            token = runner_procid.proc_start_token(int(pid))
            if token is not None:
                found[int(pid)] = token
    return found


def _install_fault(directory: Path, tag: str, fault: Fault | None) -> None:
    """H2: count every `Journal.append` call of this process, genesis included, and end the
    process at the fault. Before the SIGKILL the process names its children (the wrappers it
    started), so the unit's kill reaches a wrapper that has not written `spawn.json` yet."""
    original = Journal.append
    log = os.open(directory / f"appends-{tag}.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    calls = 0

    def die() -> None:
        (directory / f"children-{tag}.json").write_text(json.dumps(_children()))
        os.kill(os.getpid(), signal.SIGKILL)

    def append(self: Journal, *records: Any, **rows: Any) -> int:
        nonlocal calls
        calls += 1
        os.write(log, f"{calls} {' '.join(r.kind for r in records)}\n".encode())
        if fault is not None and fault.position == "before" and calls == fault.n:
            die()
        last = original(self, *records, **rows)
        if fault is not None and fault.position == "after" and calls == fault.n:
            die()
        return last

    Journal.append = append  # type: ignore[method-assign]


def engine_child(spec_path: str) -> None:
    """H1: one engine incarnation, built as the tests build one: `start_run` or `resume_run`, a
    real `ControlServer`, `LocalCommandAdapter`, the real wrapper and real commands."""
    from dsl41.runner_adapters import LocalCommandAdapter
    from dsl41.runner_control import ControlServer
    from dsl41.runner_startup import resume_run, start_run

    spec = json.loads(Path(spec_path).read_text())
    directory = Path(spec["directory"])
    root = directory / "run"
    fault = Fault(spec["fault"][0], spec["fault"][1]) if spec["fault"] else None
    _install_fault(directory, spec["tag"], fault)
    script_clock = tuple(Seen(r, tuple((f, v) for f, v in fs)) for r, fs in spec["clock"])

    async def run() -> None:
        restarting = (root / STORE_NAME).exists()
        clock = _ScriptClock(root, script_clock)
        catalog = lower_source((directory / "jobs.jil").read_text())
        options: dict[str, Any] = {
            "clock": clock,
            "adapters": {"CMD": LocalCommandAdapter(grace_seconds=WRAPPER_GRACE_S)},
            "settings": SETTINGS,
            "hold_open": True,
        }
        engine = (
            await resume_run(catalog, root, **options)
            if restarting
            else start_run(catalog, root, **options)
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        if spec["stop_at_startup"]:
            # a stop that lands while the restart still recovers, as SIGTERM would (spec-drain)
            engine.request_stop()
        try:
            horizon = datetime.fromisoformat(spec["horizon"]) if spec["horizon"] else datetime.max
            await engine.run_until_quiescent(horizon)
            if engine.exit_code is None:
                await asyncio.Event().wait()  # past the horizon: the driver's stop or the fault
        finally:
            await server.close()
            await engine.shutdown()
            engine.journal.close()

    asyncio.run(run())


# ------------------------------------------------------------------ the unit's processes


def _processes() -> dict[int, str]:
    out = subprocess.run(
        ["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=10
    ).stdout
    found = {}
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            found[int(pid)] = command
    return found


def _lives(pid: int, token: str | None) -> bool | None:
    """One reading of `pid`: True while it is the process `token` names, False when the reading
    shows no process, a zombie or another token, None when the reading failed. A failed
    reading is not gone: every wait (the unit's members and wrappers, a gate at quiescence)
    keeps waiting inside its bound, and nothing is signalled without a token that matched."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    look = runner_procid._proc_look(pid)
    if look is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return None
    found, zombie = look
    if zombie:
        return False
    return None if token is None else runner_procid.start_tokens_match(found, token)


class Unit:
    """The processes one run started (module docstring). Every pid is proven before it is used:
    a session leader by the start token its record gave (the engine's at its start, a wrapper's
    in this run's `spawn.json` or in the dying engine's list of its children), any other member
    by its session and a command line that names this run's directory, with the start token
    read when it was listed. Every signal checks that token again (`_lives`); a member that
    is gone is dropped."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        #: proven session leaders: pid -> start token
        self.leaders: dict[int, str] = {}

    def lead(self, pid: int, token: str | None) -> None:
        if token is not None:
            self.leaders.setdefault(pid, token)

    def note_wrappers(self) -> None:
        for path in (self.directory / "run" / "runs").glob("*/*/spawn.json"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                record = json.loads(path.read_text())
                self.lead(int(record["wrapper_pid"]), record["wrapper_start_time"])
        for path in self.directory.glob("children-*.json"):
            for pid, token in json.loads(path.read_text()).items():
                self.lead(int(pid), token)

    def wrappers(self) -> list[int]:
        """The live wrappers of this run: proven leaders still running as themselves."""
        self.note_wrappers()
        return [pid for pid, token in self.leaders.items() if _lives(pid, token) is not False]

    def members(self) -> dict[int, str | None]:
        """Every member not shown gone, pid -> start token, read now; None where the reading
        failed, which keeps it a member and leaves it unsignalled."""
        self.note_wrappers()
        found: dict[int, str | None] = {
            pid: token for pid, token in self.leaders.items() if _lives(pid, token) is not False
        }
        me = os.getpid()
        for pid, command in _processes().items():
            if pid == me or pid in found or str(self.directory) not in command:
                continue
            try:
                sid = os.getsid(pid)
            except OSError:
                continue
            if sid not in self.leaders:
                continue
            token = runner_procid.proc_start_token(pid)
            if _lives(pid, token) is not False:
                found[pid] = token
        return found

    def signal(self, sig: int) -> None:
        for pid, token in self.members().items():
            if token is not None and _lives(pid, token):
                with contextlib.suppress(OSError):
                    os.kill(pid, sig)

    async def end(self) -> None:
        """H5 in the `wrappers-first` order (`UNIT_ORDER`): the wrappers' own ladders first, then
        TERM, CONT, a bounded wait and KILL."""
        await _bounded(lambda: not self.wrappers(), WRAPPER_GRACE_S + 10, "the wrappers' ladders")
        self.signal(signal.SIGTERM)
        self.signal(signal.SIGCONT)
        with contextlib.suppress(TimeoutError):
            await _bounded(lambda: not self.members(), UNIT_STOP_S, "the unit's TERM")
        self.signal(signal.SIGKILL)
        await _bounded(lambda: not self.members(), 10, "the unit's KILL")


async def _bounded(predicate: Callable[[], bool], bound: float, what: str) -> None:
    deadline = time.monotonic() + bound
    while not await asyncio.to_thread(predicate):
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what}: still waiting after {bound} s")
        await asyncio.sleep(POLL_S)


# ------------------------------------------------------------------ the script


class Died(Exception):
    """The engine process ended while the driver waited on it."""


@dataclass(frozen=True)
class Send:
    """Send one event with a fixed request id; its envelope is fixed when it is first sent. A
    KILLJOB step's `ready` waits for its command's acknowledgement (H4)."""

    verb: str
    job: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Release:
    """Release one gated command, or the leftover it left (`leftover`)."""

    job: str
    run: int
    ordinal: int
    leftover: bool = False


@dataclass(frozen=True)
class Restart:
    """A death the script makes itself: SIGKILL of the engine, the unit ends what it left, and
    the next engine process opens."""


@dataclass(frozen=True)
class Stop:
    """`engine_stop` over the socket: the engine drains (spec-drain). A second one while the
    drain is unsettled moves its deadline to now."""


@dataclass(frozen=True)
class Exit:
    """Wait for the stopped engine to exit (0); the unit then ends what it left."""


@dataclass(frozen=True)
class Start:
    """Open the next engine process on the root. With `stop_at_startup` it asks for its own
    stop before its loop's first step, as a SIGTERM during the restart would, and exits."""

    stop_at_startup: bool = False


Act = Send | Release | Restart | Stop | Exit | Start


@dataclass(frozen=True)
class Step:
    name: str
    ready: Callable[[World], bool]
    act: Act | None = None


@dataclass(frozen=True)
class End:
    """One job's final row as the `status` reply shows it (I8)."""

    status: str
    run_number: int
    exit_code: int | None
    on_hold: bool = False


@dataclass
class Scenario:
    """A catalog, a script, and how its gates end. `codes` maps (job, run, ordinal) to the exit
    code a gate is released with, None for a gate the engine ends; `clock` names the records
    that move the script clock (`_ScriptClock`); `horizon` is the first incarnation's loop
    horizon; `stubborn` names the jobs whose command ignores TERM. `ends` and `runs` are the
    final state the rules give, declared in the scenario: each job's row (I8) and the (job, run
    number) pairs dispatched (I10)."""

    name: str
    jil: Callable[[Path], str]
    steps: list[Step]
    codes: Callable[[str, int, int], int | None]
    ends: Mapping[str, End]
    runs: frozenset[tuple[str, int]]
    behaviour: Mapping[str, Any] = field(default_factory=dict)
    clock: tuple[Seen, ...] = ()
    horizon: datetime | None = None
    stubborn: frozenset[str] = frozenset()
    #: a rule arm of the scenario's own: the runs a crash point adds to I10, read from its
    #: final journal; its docstring quotes the sentence that states it
    arm: Callable[[list[tuple[int, str, dict[str, Any]]]], frozenset[tuple[str, int]]] | None = None


class World:
    """What the driver reads: the store, the gates' acknowledgements and the witness log."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.root = directory / "run"
        #: the fault has fired: a wait that only orders the reference's records may pass, since
        #: a history with one more death need not make them
        self.after_fault = False

    def rows(self) -> list[tuple[int, str, dict[str, Any]]]:
        return rows(self.root)

    def engine(self) -> str | None:
        """The engine's lifecycle state in its `status` reply, or None while none answers."""
        try:
            reply = roundtrip(self.root / "control.sock", {"v": 5, "cmd": "status"}, timeout=5)
        except (OSError, ControlClientError):
            return None
        return str(reply["engine"])

    def pending(self, job: str, run: int) -> bool:
        """Whether a `dispatch_pending` record holds a start of run `run` of `job`."""
        return any(
            b["event"] == "pending" and (b["job"], b["run_number"]) == (job, run)
            for b in self.records("dispatch_pending")
        )

    def records(self, kind: str) -> list[dict[str, Any]]:
        return [body for _, found, body in self.rows() if found == kind]

    def acks(self) -> dict[str, dict[str, Any]]:
        found = {}
        for path in (self.directory / "gates").glob("*.ack"):
            found[path.name.removesuffix(".ack")] = json.loads(path.read_text())
        return found

    def acked(self, job: str, run: int, ordinal: int, leftover: bool = False) -> bool:
        name = f"{job}.{run}.{ordinal}" + (".leftover" if leftover else "")
        return (self.directory / "gates" / f"{name}.ack").exists()

    def status(self, job: str) -> str | None:
        """`job`'s status in the engine's `status` reply, or None while no engine answers."""
        try:
            reply = roundtrip(self.root / "control.sock", {"v": 5, "cmd": "status"}, timeout=5)
        except (OSError, ControlClientError):
            return None
        return str(reply["jobs"][job]["status"])

    def started(self, job: str, run: int) -> bool:
        """Whether some attempt of run `run` of `job` acknowledged its gate."""
        return any(b["job"] == job and b["run"] == run for b in self.acks().values())

    def plans(self, job: str) -> list[dict[str, Any]]:
        return [b for b in self.records("follow_up") if b["event"] == "plan" and b["job"] == job]

    def cleaned(self, job: str, run: int) -> bool:
        """Whether a stop's ladder of run `run` of `job` ended (`ladder_done`)."""
        journal = self.rows()
        mine = {
            b["attempt"]
            for _, k, b in journal
            if k == "dispatch" and (b["job"], b["run_number"]) == (job, run)
        }
        return any(
            k == "follow_up" and b["event"] == "ladder_done" and b["attempt"] in mine
            for _, k, b in journal
        )

    def outcomes(self, job: str) -> list[dict[str, Any]]:
        return [b for b in self.records("outcome") if b["job"] == job]

    def finished(self, job: str) -> bool:
        """Whether a `complete` plan of `job` is done: the oracle has the run's end."""
        rows = self.rows()
        done = {b["attempt"] for _, k, b in rows if k == "follow_up" and b["event"] == "done"}
        return any(
            k == "follow_up"
            and b["event"] == "plan"
            and b["job"] == job
            and b["plan"] == "complete"
            and b["attempt"] in done
            for _, k, b in rows
        )


def _gate_name(job: str, run: int, ordinal: int, leftover: bool) -> str:
    return f"{job}.{run}.{ordinal}" + (".leftover" if leftover else "")


class Driver:
    """One history of a scenario: the reference with `fault` None, else one crash point (H4,
    H6). The script holds the history's own stops and restarts; the fault is one more death,
    at an append of any engine process of that history, and the script then goes on: a
    successor opens at once, unless the next act would end or open an engine process anyway."""

    def __init__(self, scenario: Scenario, directory: Path, fault: Fault | None) -> None:
        self.scenario = scenario
        self.directory = directory
        self.root = directory / "run"
        self.fault = fault
        self.world = World(directory)
        self.unit = Unit(directory)
        self.client = _Client(self.root)
        self.child: subprocess.Popen[bytes] | None = None
        self.incarnation = 0
        self.envelopes: dict[str, dict[str, Any]] = {}
        self.answered: set[str] = set()
        self.released: set[str] = set()
        #: the fault has fired: every gate goes by the scenario's codes from then on
        self.fired = False
        #: the engine died by the fault and no successor is open yet
        self.down = False
        #: this engine process was asked to stop
        self.stop_asked = False
        #: the store as the crash left it, before any successor wrote
        self.crashed: list[tuple[int, str, dict[str, Any]]] | None = None
        #: each engine process's exit status, in order
        self.exits: list[int | None] = []
        #: each engine process's append calls when the history ended it: the crash points
        self.appends: list[int] = []
        self.final: list[tuple[int, str, dict[str, Any]]] = []
        self.final_status: dict[str, Any] | None = None
        self.after_quiet: list[tuple[int, str, dict[str, Any]]] = []
        #: the crashed store's WAL size at the death and when the successor starts (None: none)
        self.wal: int | None = None
        self.wal_at_successor: int | None = None
        self.seconds = 0.0

    # ---- setup and processes

    def prepare(self) -> None:
        for name in ("gates", "locks"):
            (self.directory / name).mkdir()
        (self.directory / "gate.py").write_text(GATE)
        behaviour = {**self.scenario.behaviour, "_stubborn": sorted(self.scenario.stubborn)}
        (self.directory / "behaviour.json").write_text(json.dumps(behaviour))
        (self.directory / "jobs.jil").write_text(self.scenario.jil(self.directory))

    async def open(self, *, stop_at_startup: bool = False) -> None:
        """Start the next engine process; the fault is armed in the process it names."""
        self.incarnation += 1
        tag = f"e{self.incarnation}"
        armed = self.fault if self.fault and self.fault.incarnation == self.incarnation else None
        if self.fired and self.wal is not None and self.wal_at_successor is None:
            self.wal_at_successor = _wal_size(self.root)
        spec = {
            "directory": str(self.directory),
            "tag": tag,
            "fault": [armed.position, armed.n] if armed else None,
            "clock": [[c.record, list(c.fields)] for c in self.scenario.clock],
            "horizon": (
                self.scenario.horizon.isoformat()
                if self.scenario.horizon and self.incarnation == 1
                else None
            ),
            "stop_at_startup": stop_at_startup,
        }
        spec_path = self.directory / f"spec-{tag}.json"
        spec_path.write_text(json.dumps(spec))
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from restart_sweep import engine_child; engine_child(sys.argv[2])"
        )
        log = (self.directory / f"engine-{tag}.log").open("w")
        with log:
            self.child = subprocess.Popen(
                [sys.executable, "-c", code, str(TESTS), str(spec_path)],
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        self.unit.lead(self.child.pid, runner_procid.proc_start_token(self.child.pid))
        self.down, self.stop_asked = False, False
        if stop_at_startup:
            await self._ended("its stop at startup")
            return
        await self.until(self._answers, "the control socket")

    def _answers(self) -> bool:
        try:
            roundtrip(self.client.socket, {"v": 5, "cmd": "status"}, timeout=5)
        except (OSError, ControlClientError):
            return False
        return True

    def log(self) -> str:
        return "\n".join(
            f"--- {path.name}\n{path.read_text()}"
            for path in sorted(self.directory.glob("engine-*.log"))
        )

    def _tail(self) -> str:
        return (self.directory / f"engine-e{self.incarnation}.log").read_text()[-600:]

    async def until(self, predicate: Callable[[], bool], what: str) -> None:
        """H4: wait for `predicate`, racing the engine's exit, within `BOUND_S`."""
        deadline = time.monotonic() + BOUND_S
        while True:
            if await asyncio.to_thread(predicate):
                return
            assert self.child is not None
            if self.child.poll() is not None:
                raise Died(f"e{self.incarnation} ended while waiting for {what}: {self._tail()}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"{self.label()}: waiting for {what}\n{self.log()}")
            await asyncio.sleep(POLL_S)

    async def ask(self, cmd: str, **fields: Any) -> dict[str, Any]:
        """One control request; a request the engine's death cut short is `Died`."""
        try:
            return await self.client.ask(cmd, **fields)
        except (OSError, ControlClientError) as exc:
            assert self.child is not None
            try:
                await asyncio.to_thread(self.child.wait, 5)
            except subprocess.TimeoutExpired:
                raise exc from None
            raise Died(f"e{self.incarnation} ended during {cmd}") from exc

    def label(self) -> str:
        return f"{self.scenario.name} {self.fault or 'reference'}"

    def count_appends(self) -> int:
        log = self.directory / f"appends-e{self.incarnation}.log"
        return len(log.read_text().splitlines()) if log.exists() else 0

    async def _reap(self) -> int | None:
        assert self.child is not None
        code = await asyncio.to_thread(self.child.wait, BOUND_S)
        self.exits.append(code)
        return code

    def _the_fault(self, code: int | None) -> bool:
        return (
            self.fault is not None
            and not self.fired
            and self.fault.incarnation == self.incarnation
            and code == -signal.SIGKILL
        )

    async def _fell(self, error: Exception) -> None:
        """An engine process ended where the history did not end it: the fault, which the
        driver takes (H5), or anything else, which fails the run as itself."""
        if not self._the_fault(await self._reap()):
            raise error
        await self._take_fault()

    async def _ended(self, what: str) -> None:
        """The history ends this engine process by its stop: it exits 0 and the unit ends what
        it left. Its death by the fault meanwhile is the fault's."""
        code = await self._reap()
        if self._the_fault(code):
            await self._take_fault()
            return
        if code != 0:
            raise RuntimeError(f"{self.label()}: e{self.incarnation} exited {code} at {what}")
        self.appends.append(self.count_appends())
        await self.unit.end()

    async def _take_fault(self) -> None:
        """The fault's death: keep the store as it stands, end the unit, and leave the engine
        down until the history opens a successor."""
        self.fired = True
        self.world.after_fault = True
        # the driver reads a copy, so the successor opens what the crash left, hot WAL
        # included: the last connection to close would checkpoint the WAL and delete it
        copy = self.directory / "crashed"
        copy.mkdir()
        for name in (STORE_NAME, f"{STORE_NAME}-wal", f"{STORE_NAME}-shm"):
            if (self.root / name).exists():
                shutil.copy2(self.root / name, copy / name)
        self.wal = _wal_size(self.root)
        self.crashed = rows(copy)
        await self.unit.end()
        self.down = True

    # ---- the acts

    def _rid(self, step: Step) -> str:
        return f"{self.scenario.name}:{step.name}"

    async def send(self, step: Step, act: Send) -> None:
        rid = self._rid(step)
        if rid in self.answered:
            return
        envelope = self.envelopes.get(rid)
        if envelope is None:
            status = await self.ask("status")
            envelope = {
                "verb": act.verb,
                "payload": {"job": act.job, **act.payload},
                "request_id": rid,
                "baseline_id": status["baseline_id"],
                "expect": {f"job:{act.job}": status["jobs"][act.job]["state_rev"]},
            }
            self.envelopes[rid] = envelope
        decided = self._decided(envelope["request_id"])
        answer = await self.ask("sendevent", **envelope)
        retry = 0
        while not answer["ok"] and self.fired and answer.get("code") == "precondition_failed":
            # past the fault the row may have moved before this command was admitted: the
            # unchanged envelope went first, and the operator composes it again against the
            # current revision (F2). An original already applied is no such case: its exact
            # retry is answered from its record (control-protocol §3), so a refusal is a break
            assert decided != "applied", (
                f"{self.label()}: F2: {envelope['request_id']} was applied before, and its exact"
                f" retry was refused, not answered from its record (control-protocol §3): {answer}"
            )
            retry += 1
            assert retry <= 5, (self.label(), rid, answer)
            status = await self.ask("status")
            envelope = {
                **envelope,
                "request_id": f"{rid}#{retry}",
                "expect": {f"job:{act.job}": status["jobs"][act.job]["state_rev"]},
            }
            self.envelopes[rid] = envelope  # a resend after a death repeats this one unchanged
            decided = self._decided(envelope["request_id"])
            answer = await self.ask("sendevent", **envelope)
        assert answer["ok"], (self.label(), rid, answer)
        self.answered.add(rid)

    def _decided(self, request_id: str) -> str | None:
        """The stored decision on `request_id` (`applied` or `rejected`), or None when no engine
        admitted it."""
        return next(
            (
                str(b["decision"])
                for _, kind, b in self.world.rows()
                if kind == "decision" and b.get("request_id") == request_id
            ),
            None,
        )

    def release(self, job: str, run: int, ordinal: int, leftover: bool) -> None:
        name = _gate_name(job, run, ordinal, leftover)
        code = 0 if leftover else self.scenario.codes(job, run, ordinal)
        if code is None or name in self.released:
            return
        path = self.directory / "gates" / f"{name}.go"
        path.with_suffix(".tmp").write_text(str(code))
        os.rename(path.with_suffix(".tmp"), path)
        self.released.add(name)

    def release_every_gate(self) -> None:
        """After the fault every blocker goes by the scenario's codes."""
        for name, body in self.world.acks().items():
            if name not in self.released:
                self.release(body["job"], body["run"], body["ordinal"], body["leftover"])

    async def _act(self, step: Step) -> None:
        act = step.act
        if isinstance(act, Send):
            await self.send(step, act)
        elif isinstance(act, Release):
            self.release(act.job, act.run, act.ordinal, act.leftover)
        elif isinstance(act, Restart):
            assert self.child is not None
            self.child.kill()
            await self._reap()
            self.appends.append(self.count_appends())
            await self.unit.end()
            await self.open()
        elif isinstance(act, Stop):
            # the script stops a running engine; a stop during a restart is `Start`'s own. Past
            # the fault the codes may let a drain the script started end before a second stop:
            # an engine that already stopped, or exited 0, needs none (`Exit` reaps it)
            assert self.child is not None
            try:
                await self.until(
                    lambda: self.world.engine() in ("RUNNING", "DRAINING", "STOPPED"),
                    "a running engine",
                )
                if self.world.engine() != "STOPPED":
                    answer = await self.ask("engine_stop")
                    assert answer["ok"], (self.label(), answer)
            except Died:
                if self.child.returncode != 0:
                    raise
            self.stop_asked = True
        elif isinstance(act, Exit):
            if not self.stop_asked:
                # the stop went to a process the fault ended; this one is asked again
                answer = await self.ask("engine_stop")
                assert answer["ok"], (self.label(), answer)
            await self._ended(step.name)
        elif isinstance(act, Start):
            await self.open(stop_at_startup=act.stop_at_startup)

    # ---- the run

    async def run(self) -> None:
        self.prepare()
        try:
            await self._history()
            await self._stop()
            await self._quiet_restart()
        finally:
            await self.close()

    async def _history(self) -> None:
        """The script in order to quiescence. The fault's death makes the driver open a
        successor before the next step, unless that step ends this process (`Exit`, `Restart`
        then only opens one) or opens the next (`Start`). Past the fault a `Release` step is
        skipped, since it only orders the reference: the scenario's codes release every gate."""
        steps = self.scenario.steps
        index, opened = 0, False
        while True:
            try:
                if not opened:
                    opened = True
                    await self.open()
                if index == len(steps):
                    if self.down:
                        await self.open()
                    await self._quiescent(release=self.fired)
                    break
                step = steps[index]
                if self.fired and isinstance(step.act, Release):
                    index += 1  # it orders the reference; past the fault the codes release
                    continue
                if self.down:
                    if isinstance(step.act, Exit):
                        index += 1
                        continue
                    if isinstance(step.act, Start):
                        await self.open(stop_at_startup=step.act.stop_at_startup)
                        index += 1
                        continue
                    await self.open()
                    if isinstance(step.act, Restart):
                        index += 1
                        continue

                def ready(step: Step = step) -> bool:
                    if self.fired:
                        self.release_every_gate()
                    return step.ready(self.world)

                await self.until(ready, step.name)
                await self._act(step)
                index += 1
            except Died as error:
                await self._fell(error)
        self.appends.append(self.count_appends())

    async def _quiescent(self, *, release: bool = False) -> None:
        def settled() -> bool:
            if release:
                self.release_every_gate()
            return quiet(self.world, self.scenario) is None

        while True:
            try:
                await self.until(settled, "quiescence")
            except TimeoutError as exc:
                named = [*still_open(self.world.rows()), f"{quiet(self.world, self.scenario)}"]
                raise TimeoutError(f"{self.label()}: no quiescence: {'; '.join(named)}") from exc
            last = len(self.world.rows())
            await self.ask("status")  # the loop has passed every synchronous step
            if len(self.world.rows()) == last and settled():
                return

    async def _stop(self) -> None:
        assert self.child is not None
        answer = await self.ask("engine_stop")
        assert answer["ok"], answer
        code = await self._reap()
        assert code == 0, f"{self.label()}: the engine's stop exited {code}\n{self.log()}"

    async def _quiet_restart(self) -> None:
        """I9's restart: one more incarnation after quiescence, stopped once it started."""
        self.final = self.world.rows()
        await self.open()
        await self.until(
            lambda: (
                sum(
                    1
                    for _, kind, body in self.world.rows()[len(self.final) :]
                    if kind == "engine" and body["event"] == "started"
                )
                == 1
            ),
            "the quiet restart",
        )
        self.final_status = await self.ask("status")
        await self._quiescent()
        await self._stop()
        self.after_quiet = self.world.rows()[len(self.final) :]

    async def close(self) -> None:
        """H8: every process of every session this run started ends here."""
        if self.child is not None and self.child.poll() is None:
            self.child.kill()
            await asyncio.to_thread(self.child.wait, BOUND_S)
        self.unit.note_wrappers()
        for name in self.world.acks():
            # a gate nobody waits for any more exits on its own once released
            path = self.directory / "gates" / f"{name}.go"
            if not path.exists():
                path.write_text("0")
        with contextlib.suppress(TimeoutError):
            await _bounded(lambda: not self.unit.members(), 5, "released gates")
        self.unit.signal(signal.SIGKILL)
        await _bounded(lambda: not self.unit.members(), 10, "the run's last processes")


def quiet(world: World, scenario: Scenario) -> str | None:
    """Why the run is not quiescent, or None: an open attempt, pending start or plan step, or a
    gate still running, named as not released when the codes would release it. A gate the
    engine's death or a stop ended needs no release."""
    table = open_work(world.rows())
    if table:
        return table
    for name, body in world.acks().items():
        if _lives(body["pid"], body["token"]) is False:
            continue
        code = 0 if body["leftover"] else scenario.codes(body["job"], body["run"], body["ordinal"])
        released = (world.directory / "gates" / f"{name}.go").exists()
        return f"gate {name} {'still runs' if code is None or released else 'not released'}"
    return None


def _wal_size(root: Path) -> int | None:
    wal = root / f"{STORE_NAME}-wal"
    return wal.stat().st_size if wal.exists() else None


def still_open(journal: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    """A run that never reached quiescence, by invariant: every pending record with no closer
    (I4), every plan step with no done mark (I5), and every attempt with no end."""
    closed = {b["discharges"] for _, k, b in journal if k == "dispatch" and "discharges" in b}
    closed |= {
        b["pending"] for _, k, b in journal if k == "dispatch_pending" and b["event"] != "pending"
    }
    done = {
        (b["attempt"], b["step"])
        for _, k, b in journal
        if k == "follow_up" and b["event"] == "done"
    }
    found = [
        f"I4: pending {seq} ({b['job']}.{b['run_number']}) is not closed"
        for seq, k, b in journal
        if k == "dispatch_pending" and b["event"] == "pending" and seq not in closed
    ]
    found += [
        f"I5: plan {seq} ({b['job']}.{b['run_number']} {b['plan']}) step {i} has no done mark"
        for seq, k, b in journal
        if k == "follow_up" and b["event"] == "plan"
        for i, _ in enumerate(b["steps"])
        if (b["attempt"], i) not in done
    ]
    attempts = open_work(journal)
    if attempts is not None and attempts.startswith("open attempts"):
        found.append(f"quiescence: {attempts}")
    return found


def open_work(journal: list[tuple[int, str, dict[str, Any]]]) -> str | None:
    """What the store leaves open: an attempt with no end, a pending start, a plan step with no
    done mark (the open table's fold, read from the records)."""
    attempts: dict[str, str] = {}
    pending: set[int] = set()
    plans: dict[str, int] = {}
    for seq, kind, body in journal:
        if kind == "dispatch":
            attempts[body["attempt"]] = f"{body['job']}.{body['run_number']}.{body['ordinal']}"
            pending.discard(body.get("discharges", -1))
        elif kind == "outcome" and body.get("ladder") != "running":
            attempts.pop(body["attempt"], None)
        elif kind == "dispatch_pending":
            if body["event"] == "pending":
                pending.add(seq)
            else:
                pending.discard(body["pending"])
        elif kind == "follow_up":
            if body["event"] == "ladder_done":
                attempts.pop(body["attempt"], None)
            elif body["event"] == "plan" and body["steps"]:
                plans[body["attempt"]] = len(body["steps"])
            elif body["event"] == "done":
                plans.pop(body["attempt"], None)
    if attempts:
        return f"open attempts {sorted(attempts.values())}"
    if pending:
        return f"pending starts {sorted(pending)}"
    if plans:
        return f"open plans {sorted(plans)}"
    return None


# ------------------------------------------------------------------ determinism (H7)

#: the fields of a record that name a seq: compared relative to the record's own seq
_SEQ_FIELDS = ("discharges", "pending", "seq", "first_dispatch_seq")


def normalised(journal: list[tuple[int, str, dict[str, Any]]]) -> list[tuple[Any, ...]]:
    """H7: each record as kind, event, job, run number, ordinal, outcome, plan and the seqs it
    names, relative to its own; attempts by (job, run, ordinal), never by uuid."""
    names: dict[str, str] = {}
    for _, kind, body in journal:
        if kind == "dispatch":
            names[body["attempt"]] = f"{body['job']}.{body['run_number']}.{body['ordinal']}"
        elif kind == "follow_up" and body["event"] == "plan":
            for step in body["steps"]:
                if "attempt" in step:
                    names[step["attempt"]] = f"{body['job']}.{body['run_number']}.{step['ordinal']}"
    out = []
    for seq, kind, body in journal:
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        refs = tuple(
            (name, body[name] - seq)
            for name in _SEQ_FIELDS
            if isinstance(body.get(name), int) and not isinstance(body.get(name), bool)
        )
        steps = tuple(
            (step["step"], names.get(step.get("attempt", ""), "")) for step in body.get("steps", ())
        )
        out.append(
            (
                kind,
                body.get("event") or body.get("kind") or body.get("decision"),
                body.get("job") or payload.get("job"),
                body.get("run_number"),
                body.get("ordinal"),
                body.get("outcome") or payload.get("status"),
                body.get("plan"),
                names.get(body.get("attempt", ""), body.get("attempt") and "?"),
                body.get("cause"),
                body.get("ladder"),
                body.get("step"),
                body.get("source"),
                steps,
                refs,
            )
        )
    return out


# ------------------------------------------------------------------ the invariants


def check_invariants(driver: Driver, reference: Driver) -> list[str]:
    """I1 to I10 over one crash point's final store, spool and witness log; answers each broken
    invariant with its evidence."""
    broken: list[str] = []
    final = driver.final
    if driver.crashed is None:
        return ["H2: the fault never fired"]
    crashed = driver.crashed
    assert driver.fault is not None
    k = driver.fault.incarnation
    calls = len((driver.directory / f"appends-e{k}.log").read_text().splitlines())
    if driver.exits[k - 1] != -signal.SIGKILL or calls != driver.fault.n:
        broken.append(f"H2: e{k} ended with {driver.exits[k - 1]} at append call {calls}")
    # I1: the final successor started, and only the driver's stop ended it
    if not any(k == "engine" and b["event"] == "started" for _, k, b in final[len(crashed) :]):
        broken.append("I1: the successor recorded no `engine started`")
    if driver.exits[-2:] != [0, 0]:
        broken.append(f"I1: exits {driver.exits}")
    # H5: the successor opened the store as the crash left it, its WAL untouched by the driver
    if driver.wal and driver.wal_at_successor != driver.wal:
        broken.append(f"H5: the WAL was {driver.wal} bytes at the death, {driver.wal_at_successor}")
    # I2: the successor's journal begins with the crashed journal
    if final[: len(crashed)] != crashed:
        broken.append("I2: the successor's journal does not begin with the crashed journal")
    # H7: the crashed records are a prefix of the reference's
    mine, theirs = normalised(crashed), normalised(reference.final)
    differ = [i for i, (a, b) in enumerate(zip(mine, theirs, strict=False)) if a != b]
    if differ or len(mine) > len(theirs):
        at = differ[0] if differ else len(theirs)
        broken.append(f"H7: record {at} is {mine[at]}, the reference's {theirs[at : at + 1]}")
    broken += _once(final)
    broken += _pending_closed(final)
    broken += _plans_done(final)
    broken += _no_overlap(driver.directory)
    broken += _nothing_lost(driver.root, final)
    broken += declared(driver)
    # I9: a restart after quiescence appends no dispatch and no pending start
    late = [k for _, k, _ in driver.after_quiet if k in ("dispatch", "dispatch_pending")]
    if late:
        broken.append(f"I9: the quiet restart appended {late}")
    return broken


def _once(final: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    """I3: no two dispatches share (job, run, ordinal)."""
    counts = Counter(
        (b["job"], b["run_number"], b["ordinal"]) for _, k, b in final if k == "dispatch"
    )
    return [f"I3: {key} dispatched {n} times" for key, n in counts.items() if n > 1]


def _pending_closed(final: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    """I4: every pending start is closed exactly once, by one dispatch or one discharge."""
    pending = [s for s, k, b in final if k == "dispatch_pending" and b["event"] == "pending"]
    broken = []
    for seq in pending:
        closers = [
            s
            for s, k, b in final
            if (k == "dispatch" and b.get("discharges") == seq)
            or (k == "dispatch_pending" and b["event"] != "pending" and b["pending"] == seq)
        ]
        if len(closers) != 1:
            broken.append(f"I4: pending {seq} closed by {closers}")
    return broken


def _plans_done(final: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    """I5: every plan step has exactly one done mark."""
    broken = []
    for seq, kind, body in final:
        if kind != "follow_up" or body["event"] != "plan":
            continue
        for index, _ in enumerate(body["steps"]):
            marks = [
                s
                for s, k, b in final
                if k == "follow_up"
                and b["event"] == "done"
                and b["attempt"] == body["attempt"]
                and b["step"] == index
            ]
            if len(marks) != 1:
                broken.append(f"I5: plan {seq} step {index} done by {marks}")
    return broken


def _no_overlap(directory: Path) -> list[str]:
    """I6: by the witness log, the commands of two attempts of one job never run at the same
    time. A command's leftover is not counted: it may run beside the next attempt (DL-576). The
    gate's per-command lock records `overlap` when a command starts while another's is alive;
    start and exit lines bound the intervals the log can close."""
    path = directory / "witness.log"
    lines = path.read_text().splitlines() if path.exists() else []
    broken = [f"I6: {line}" for line in lines if line.startswith("overlap ")]
    started: dict[str, int] = {}
    for at, line in enumerate(lines):
        word, name, *_ = line.split()
        if name.endswith(".leftover"):
            continue
        if word == "start":
            started[name] = at
        elif word == "exit":
            # a killed process writes no exit line: only the lock bounds its life
            job = name.split(".")[0]
            broken += [
                f"I6: {other} started while {name} ran"
                for other, begun in started.items()
                if other.split(".")[0] == job
                and other.split(".")[:3] != name.split(".")[:3]
                and started[name] < begun < at
            ]
    return broken


def _nothing_lost(root: Path, final: list[tuple[int, str, dict[str, Any]]]) -> list[str]:
    """I7: every start the journal decided is, at quiescence, a dispatch, a closed pending record,
    a done plan step, or a recorded supersession. The decided starts are the runs replay plans
    from the applied inputs (`Replay.spawns`: `dispatch_plan` over each input, which leaves out
    a start the input itself ended, DL-551), every run a
    `dispatch_pending` names (a start held back by a drain, a held group or a recovery's
    `_owe`), and every replacement a plan step names. A start in `Replay.spawns` with no
    dispatch and no pending record is the start `_discharge_pending`'s second loop exists for
    (DL-102): one the previous engine decided and never recorded."""
    from dsl41.runner_journal import open_reader, replay_store

    with contextlib.closing(open_reader(root)) as store:
        spawns = replay_store(store, where=str(root)).replay.spawns
    dispatched = {(b["job"], b["run_number"]) for _, k, b in final if k == "dispatch"}
    pending = {
        (b["job"], b["run_number"])
        for _, k, b in final
        if k == "dispatch_pending" and b["event"] == "pending"
    }
    broken = [
        f"I7: {job}.{run} was decided and is neither dispatched nor pending"
        for job, run in sorted(spawns - dispatched - pending)
    ]
    # a pending record or a plan step is closed by I4 and I5; a closed one is its supersession
    return broken


def declared(driver: Driver) -> list[str]:
    """I8 and I10 against the scenario's declared final state, for a crash point and for the
    reference alike. I8: each job's `status`, `run_number`, `exit_code` and `on_hold` in the
    status reply. I10: the (job, run number) pairs that were dispatched; a rerun may change an
    ordinal, never a run number.

    The rules that may change a crash point's expectation are DL-424 (a lost attempt runs again
    as the run's next attempt and uses one up), DL-485 (a marked job is held) and E9 (a start
    missed while down is dropped). In S1 and S2 none changes it: DL-424 shifts ordinals only,
    and every scenario code exits as the declaration says at any ordinal the shift reaches; the
    harness marks no job; no job starts on a schedule. One rule outside those three does change
    it (`overdue_before_launch`)."""
    if driver.final_status is None:
        return ["I8: the run has no final statuses"]
    broken = []
    for job, want in driver.scenario.ends.items():
        row = driver.final_status["jobs"][job]
        found = End(row["status"], row["run_number"], row["exit_code"], row["on_hold"])
        if found != want:
            broken.append(f"I8: {job} ends {found}, declared {want}")
    dispatched = {(b["job"], b["run_number"]) for _, k, b in driver.final if k == "dispatch"}
    dropped = overdue_before_launch(driver)
    runs = driver.scenario.runs - dropped
    if driver.scenario.arm is not None and driver.crashed is not None:
        runs |= driver.scenario.arm(driver.final)
    if dispatched != runs:
        broken.append(f"I10: runs dispatched {sorted(dispatched)}, expected {sorted(runs)}")
    broken += [_deadline_first(driver, job, run) for job, run in sorted(dropped)]
    return [line for line in broken if line]


def _deadline_first(driver: Driver, job: str, run: int) -> str:
    """The mechanism of a dropped start, from the final journal: the job's deadline ends the
    run (a time observation whose decision moves the job's row) before the start's pending
    record is discharged. Answers why not, or the empty string."""
    final = driver.final
    after = len(driver.crashed or [])
    moved = {
        b["index"]: b["revisions"] for _, k, b in final if k == "decision" and "revisions" in b
    }
    pending = [
        seq
        for seq, k, b in final
        if k == "dispatch_pending"
        and b["event"] == "pending"
        and (b["job"], b["run_number"]) == (job, run)
    ]
    discharged = [
        seq
        for seq, k, b in final
        if k == "dispatch_pending" and b["event"] == "discharged" and b["pending"] in pending
    ]
    deadline = [
        seq
        for seq, k, b in final[after:]
        if k == "input" and b.get("kind") is None and f"job:{job}" in moved.get(b["index"], {})
    ]
    if not discharged or not deadline or deadline[0] > discharged[0]:
        return (
            f"I10: {job}.{run} was dropped, but its deadline (seq {deadline[:1]}) does not come"
            f" before the discharge of its pending start (seq {discharged[:1]})"
        )
    return ""


def overdue_before_launch(driver: Driver) -> set[tuple[str, int]]:
    """The starts a crash point's expectation drops from I10. A start the crashed journal decided
    and never dispatched is owed as pending work (DL-102), and DL-425's RESUME paragraph rules
    its order: "Due timers and reconciliation run before any recovered start is dispatched, so a
    start an overdue deadline would end is never launched". The recovery barrier holds the
    start until that due work has run (runner-design §7, step 5). So a `term_run_time` already
    past at the restart ends the run first and the start is discharged, never dispatched. Read
    from the crashed journal: the decided starts with no dispatch, of a job whose
    `term_run_time` from the start's instant falls at or before the restart's clock (LATER once
    the script clock has moved). The job's row still ends as declared (I8), and
    `_deadline_first` checks the order in the final journal."""
    from dsl41.runner_journal import open_reader, replay_store

    crashed = driver.crashed or []
    if not crashed or not driver.scenario.clock or not clock_moved(driver.scenario.clock, crashed):
        return set()
    with contextlib.closing(open_reader(driver.directory / "crashed")) as store:
        replayed = replay_store(store, where="the crashed store")
    dispatched = {(b["job"], b["run_number"]) for _, k, b in crashed if k == "dispatch"}
    dropped = set()
    for job, run in replayed.replay.spawns - dispatched:
        row = replayed.oracle.store.job[job]
        minutes = replayed.oracle.catalog.jobs[job].sem.term_run_time_min
        if minutes and row.status_at is not None:
            if row.status_at + timedelta(minutes=minutes) <= LATER:
                dropped.add((job, run))
    return dropped


# ------------------------------------------------------------------ the sweep


def _mark(directory: Path, broken: list[str]) -> list[str]:
    """Keep a broken point's directory for diagnosis. A directory that is gone does not hide the
    point's findings: the point still reports them, and says the directory went."""
    try:
        (directory / "broken").write_text("\n".join(broken))
    except OSError as exc:
        return [f"H8: the point's directory went before its report: {exc}"]
    return []


@dataclass
class Point:
    #: None for the reference run
    fault: Fault | None
    broken: list[str]
    directory: Path
    seconds: float
    #: the crash left a non-empty WAL, which the successor opened as it was
    hot: bool = False


#: the crash points of one position, split so the genesis point is its own pytest item
PARTS = ("genesis", "rest", "all")
#: the death before the first append: the store holds no journal record (DL-504)
GENESIS = Fault("before", 1)


def refusal(store: Path) -> str:
    """The successor's refusal of a store with no journal record (`_check_journaled`, DL-504)."""
    return (
        f"{store}: the store holds no journal record: the first start of this run root did not"
        f" finish. If this root has never run a job, remove {store.name} with its -wal and -shm"
        " files and start again; otherwise restore the store (DL-504)"
    )


def numbers(part: str, appends: list[int]) -> list[tuple[int, int]]:
    """(engine process, append call) of every crash point of a history: `genesis` is call 1 of
    the first process, `rest` every other call of every process, `all` every call."""
    every = [(k, n) for k, total in enumerate(appends, 1) for n in range(1, total + 1)]
    return {"genesis": every[:1], "rest": every[1:], "all": every}[part]


def refused(driver: Driver, error: Exception) -> list[str]:
    """The declared result of the genesis point: the successor, e2, ends with the refusal on its
    log, the store and its WAL are byte for byte what the crash left, and the run leaves no
    process (the caller's H8)."""
    if not isinstance(error, Died) or driver.incarnation != 2:
        return [f"run: {type(error).__name__}: {error}"]
    broken: list[str] = []
    if driver.exits != [-signal.SIGKILL, 1]:
        broken.append(f"genesis: exits {driver.exits}, not the fault and a refused start")
    if refusal(driver.root / STORE_NAME) not in (driver.directory / "engine-e2.log").read_text():
        broken.append(f"genesis: e2 did not refuse by name\n{driver.log()}")
    # the `-shm` index is not compared: the driver's own read-only reads (`close`) rewrite it
    for name in (STORE_NAME, f"{STORE_NAME}-wal"):
        crashed, now = driver.directory / "crashed" / name, driver.root / name
        if crashed.exists() != now.exists() or (
            crashed.exists() and crashed.read_bytes() != now.read_bytes()
        ):
            broken.append(f"genesis: the refused start changed {name}")
    return broken


def verdict(points: list[Point]) -> None:
    """Pass when no point broke an invariant. A broken point fails as itself and keeps its
    directory."""
    if any(p.broken for p in points):
        raise AssertionError(report(points))
    # the H5 check is not vacuous: some crash left a hot WAL for its successor
    assert any(p.hot for p in points), "no crash left a hot WAL"


#: each scenario's reference run, made once per process: every item of a scenario's sweep
#: compares its crash points with the same history (H7, I8, I10)
_REFERENCES: dict[str, tuple[Driver, list[Point]]] = {}


async def _reference(scenario: Scenario, directory: Path) -> tuple[Driver, list[Point]]:
    """The history with no fault, and why it broke, as points of their own."""
    reference = Driver(scenario, directory, None)
    failed: list[Point] = []
    started = time.monotonic()
    try:
        await reference.run()
    except Exception as exc:  # the crash points still run and report
        # the first incarnation's records stand; a check that needs the rest says so
        reference.final = reference.world.rows()
        broken = [f"run: {type(exc).__name__}: {exc}", *_once(reference.final)]
        broken += _mark(reference.directory, broken)
        failed.append(Point(None, broken, reference.directory, 0.0))
    else:
        if broken := declared(reference):
            broken += _mark(reference.directory, broken)
            failed.append(Point(None, broken, reference.directory, 0.0))
    if leftover := await asyncio.to_thread(reference.unit.members):
        failed.append(Point(None, [f"H8: left behind {leftover}"], reference.directory, 0.0))
    reference.seconds = time.monotonic() - started
    assert sum(reference.appends) > 0, failed
    return reference, failed


async def sweep(
    scenario: Scenario, position: str, make_directory: Callable[[], Path], part: str = "all"
) -> tuple[Driver, list[Point]]:
    """The reference run, then one crash run per append call of every engine process of its
    history that `part` names, at most `CONCURRENCY` at once. A crash point that breaks an
    invariant keeps its directory."""
    started = time.monotonic()
    if scenario.name not in _REFERENCES:
        _REFERENCES[scenario.name] = await _reference(scenario, make_directory())
    reference, made = _REFERENCES[scenario.name]
    failed = list(made)
    limit = asyncio.Semaphore(CONCURRENCY)

    async def point(k: int, n: int) -> Point:
        async with limit:
            directory = make_directory()
            driver = Driver(scenario, directory, Fault(position, n, k))
            started = time.monotonic()
            genesis = driver.fault == GENESIS
            try:
                await driver.run()
                broken = (
                    ["genesis: the successor was not refused"]
                    if genesis
                    else check_invariants(driver, reference)
                )
            except Exception as exc:  # a crash point reports, the sweep goes on
                # the store as the run left it still answers I3
                broken = (
                    refused(driver, exc)
                    if genesis
                    else [f"run: {type(exc).__name__}: {exc}", *_once(driver.world.rows())]
                )
            leftover = await asyncio.to_thread(driver.unit.members)
            if leftover:
                broken.append(f"H8: left behind {leftover}")
            if broken:
                broken += _mark(directory, broken)
            hot = bool(driver.wal) and driver.wal_at_successor == driver.wal
            return Point(driver.fault, broken, directory, time.monotonic() - started, hot)

    points = await asyncio.gather(*(point(k, n) for k, n in numbers(part, reference.appends)))
    reference.seconds = time.monotonic() - started
    return reference, failed + list(points)


def report(points: Iterable[Point]) -> str:
    return "\n".join(
        f"{p.fault or 'reference'} ({p.directory}): " + "; ".join(p.broken)
        for p in points
        if p.broken
    )


def budget(reference: Driver, points: list[Point]) -> str:
    """The sweep's size and time: append calls, crash points, the slowest point, the whole."""
    crashes = [p for p in points if p.fault is not None]
    position = crashes[0].fault.position if crashes and crashes[0].fault else "?"
    return (
        f"{reference.scenario.name} {position}: {reference.appends} append calls by process,"
        f" {len(crashes)} crash points, slowest {max(p.seconds for p in crashes):.1f} s,"
        f" sweep {reference.seconds:.1f} s"
    )


#: the three items of every scenario's sweep: `before 1` ends in the refusal (`refused`), every
#: other point passes the invariants
POSITIONS = [
    pytest.param("before", "genesis", id="before-1"),
    pytest.param("before", "rest", id="before-2-on"),
    pytest.param("after", "all", id="after"),
]


def check(scenario: Scenario, position: str, part: str) -> None:
    """One item of a scenario's sweep (`POSITIONS`): I1 to I10 at every crash point it names."""
    with directories() as make:
        reference, points = asyncio.run(sweep(scenario, position, make, part))
        assert points, "a sweep with no crash point proves nothing"
        print(budget(reference, points))
        verdict(points)


@contextlib.contextmanager
def directories() -> Iterator[Callable[[], Path]]:
    """Short directories for the sweep's runs (AF_UNIX paths); a broken point's stays."""
    made: list[Path] = []

    def make() -> Path:
        made.append(Path(tempfile.mkdtemp(prefix="dsl41-", dir="/tmp")))
        return made[-1]

    try:
        yield make
    finally:
        for directory in made:
            if not (directory / "broken").exists():
                shutil.rmtree(directory, ignore_errors=True)
