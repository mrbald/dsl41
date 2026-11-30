"""The engine's side of the attempt and engine lifecycle tiers (spec-wiring 2b, DL-426).

`runner_attempts` holds the two tiers and asks the world for what they need through two
protocols, `Processes` and `EngineEffects`. `EngineStops` is the engine's implementation of
both. `Observer` turns one attempt's adapter reports into the attempt tier's observations.

A running attempt is stopped only through its wrapper (DL-576). A KILLJOB writes one `kill`
line with its signals on the wrapper's pipe; every other stop closes the pipe; a wrapper that
has not got its whole spec line is killed (`Launch.release`, DL-575). The engine sends no
signal to the command and reads no `/proc` for it: the attempt ends when its wrapper exits,
and nothing is looked for after that. A wrapper that exits with no record and was not killed by
the engine is lost: on Linux the processes carrying the attempt's marker (`DSL41_COOKIE`) are
read twice, `LOST_LOOK_GAP_S` apart, and KILLed (`end_lost`).

A restart still reads what the engine that died left, as spec-restart §3 says: one scan of the
processes carrying a cookie of this run root (`scan`), and what is left of each open attempt
(`left`), which its first reading TERMs. `restart_ladder` finishes that reading before the
catch-up observes the attempts: the grace, then the KILL of what is left. Where the cookie can
be read (`runner_procid.ours` on Linux), what is left is the union of the recorded process
group's live members and the processes carrying the attempt's cookie, whatever their group,
the wrapper left out. A group is proven the attempt's only by a reading (its leader passes its
start token, a member carries the cookie), and the proof holds while the group has members. A
reading that fails is `unknown`. Elsewhere the leader's start token and the group decide, and
the ladder runs on the group.

The drain's deadline runs on the process's monotonic clock: it bounds real processes, whatever
clock domain the engine reads (DL-426).
"""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from dsl41 import runner_procid as _procid
from dsl41.runner_procid import NOTHING_LEFT, Left
from dsl41.engine_charts import AttemptOutcome
from dsl41.runner_adapters import Launch, stop_ladder
from dsl41.runner_attempts import NO_GROUP
from dsl41.runner_config import EngineSettings
from dsl41.runner_journal import best_effort_report
from dsl41.time_watchdog import time_watchdog

if TYPE_CHECKING:  # annotation only
    from dsl41.runner import Engine

#: The gap between the two looks for the processes of a lost wrapper's attempt (DL-576).
LOST_LOOK_GAP_S: Final = 0.05
#: The note of an attempt of an earlier run that keeps a later run of its job back.
STOP_IN_PROGRESS: Final = "stop in progress"


@dataclass
class AttemptFacts:
    """What the engine knows of one observed attempt: the run it belongs to, its ordinal, its
    spool and invocation, the replaced stop cause or failing exit (`after`, DL-485), the
    adapter's hold on its wrapper, the KILLJOB signals its stop sends, and when its stop
    began (DL-426, DL-576)."""

    run_id: str
    job: str
    run_number: int
    ordinal: int
    spool: Path
    env: dict[str, str] = field(default_factory=dict)
    after: str | None = None
    launch: Launch | None = None
    #: the wrapper has exited (or belonged to an earlier engine), and the plan is done
    exited: bool = False
    finished: bool = False
    #: the signals of the KILLJOB that stops it, written as its `kill` line (DL-462)
    kill_signals: tuple[int, ...] | None = None
    #: the signals of the `kill` line its stop wrote, empty when it wrote none: the drain's
    #: deadline covers their sequence (DL-576)
    kill_line: tuple[int, ...] = ()
    #: when the engine took its stop, ISO-8601: a command that outlives its KILL keeps the
    #: attempt STOPPING, shown with this time (DL-576)
    stop_began: str | None = None


class Observer:
    """One attempt's adapter reports, posted to the attempt tier under its run id."""

    def __init__(self, stops: EngineStops, run_id: str) -> None:
        self.stops = stops
        self.run_id = run_id

    def spawn_recorded(self, spawn: Mapping[str, Any]) -> None:
        self.stops.engine.attempts.spawn_recorded(self.run_id, spawn)

    def status_recorded(self, status: Mapping[str, Any]) -> None:
        self.stops.engine.attempts.status_recorded(self.run_id, status)

    def spawn_failed(self, error: str) -> None:
        self.stops.engine.attempts.spawn_failed(self.run_id, error)

    def wrapper_exited(self, spawn: Mapping[str, Any] | None) -> None:
        self.stops.engine.attempts.wrapper_exited(self.run_id, spawn)


def _pids(pids: Mapping[int, Any] | set[int]) -> str:
    return " ".join(str(pid) for pid in sorted(pids)) or "?"


#: a shared scan not yet made: `left` scans for itself
_UNSCANNED: Final = object()


class EngineStops:
    """`Processes` and `EngineEffects` for one engine (module docstring)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.boot_id = _procid.current_boot_id()
        #: Linux scans with either primitive (DL-436).
        self.scan_available = sys.platform.startswith("linux")
        self.pidfd = self.scan_available and _procid.pidfd_supported()
        #: Serving starts have a run root; in-memory rehearsals log no primitive (DL-436).
        if self.scan_available and engine.run_root is not None:
            primitive = "pidfd" if self.pidfd else "os.kill (start-token check)"
            best_effort_report(f"dsl41: cookie scan signalling: {primitive}")
        #: by attempt: its cookie and the spawn record a restart read; by recorded group: its
        #: boot and attempt
        self._cookies: dict[str, str] = {}
        self._spawns: dict[str, Mapping[str, Any]] = {}
        self._boots: dict[tuple[int, str], object] = {}
        self._runs: dict[tuple[int, str], str] = {}
        #: the recorded groups a restart's reading proved the attempt's: every member is ours
        #: until a reading finds the group empty. `left` alone adds to it
        self._proven: set[tuple[int, str]] = set()
        #: the attempts whose processes a restart's first reading TERMed: their ladder starts
        #: at the grace (spec-restart §3)
        self.termed: set[str] = set()
        #: the drain's deadline, while one is armed
        self._deadline: asyncio.TimerHandle | None = None

    # -- what the engine knows of an attempt's processes

    def note_boot(self, spawn: Mapping[str, Any]) -> None:
        """Keep a `spawn.json` a restart read: under its run id, and its boot and run under the
        group it names. A record proves nothing about the group now: only `left`'s readings
        do."""
        pgid, token = spawn.get("command_pgid"), spawn.get("command_start_time")
        run_id = spawn.get("run_id")
        if isinstance(run_id, str):
            self._spawns[run_id] = spawn
        if isinstance(pgid, int) and isinstance(token, str):
            self._boots[(pgid, token)] = spawn.get("boot_id", self.boot_id)
            if isinstance(run_id, str):
                self._runs[(pgid, token)] = run_id

    def note_cookie(self, attempt: str, env: Mapping[str, str]) -> None:
        """Keep the cookie the attempt's `dispatch` record holds, if it holds one."""
        cookie = env.get(_procid.COOKIE_ENV)
        if cookie is not None:
            self._cookies[attempt] = cookie

    def forget(self, attempt: str) -> None:
        """Drop everything kept of an attempt the engine forgets, in one place."""
        self._cookies.pop(attempt, None)
        self.termed.discard(attempt)
        for group in [g for g, run in self._runs.items() if run == attempt]:
            del self._runs[group]
            self._boots.pop(group, None)
            self._proven.discard(group)
        self._spawns.pop(attempt, None)

    # -- a restart's reading (spec-restart §3)

    def scan(self) -> _procid.Ours | None:
        """One scan of every process of this uid carrying a cookie of this run root, None where
        the scan cannot decide (spec-restart §3)."""
        if not self.scan_available:
            return None
        with time_watchdog("scanning /proc for the processes of this run root"):
            return _procid.ours(f"{self.engine.root_id}.")

    def left(
        self, pgid: int, start_token: str, attempt: str | None = None, scan: object = _UNSCANNED
    ) -> Left:
        """What is left of the command recorded as group `pgid` with leader token
        `start_token`, the attempt's run id found from the group when not given (module
        docstring). A group recorded under another boot left nothing (DL-42 item 5). `scan` is
        a shared scan of every cookie (the restart's first reading). `NO_GROUP` reads the
        cookie's processes alone; its caller names the attempt."""
        if self._boots.get((pgid, start_token), self.boot_id) != self.boot_id:
            return NOTHING_LEFT
        attempt = attempt or self._runs.get((pgid, start_token))
        cookie = None if attempt is None else self._cookies.get(attempt)
        if pgid == NO_GROUP and (cookie is None or not self.scan_available):
            return NOTHING_LEFT  # nothing names a process of it
        leader = pgid != NO_GROUP and _procid.verify_alive(pgid, start_token)
        if cookie is None or not self.scan_available:
            # the check from before the cookie: the leader's token
            return Left("ours", reason="leader") if leader else NOTHING_LEFT
        # scan_available gates this path and every shared scan (DL-431, DL-436).
        with time_watchdog(f"scanning /proc for what is left of {attempt} (group {pgid})"):
            found = _procid.ours(cookie) if scan is _UNSCANNED else cast(_procid.Ours, scan)
            group = {} if pgid == NO_GROUP else _procid.linux_group_pids(pgid)
        wrapper = self._spawns.get(attempt or "", {}).get("wrapper_pid")
        mine = {pid: start for pid, (run, start) in found.pids.items() if run == attempt}
        members = group or {}
        key = (pgid, start_token)
        if group is not None and not members:
            self._proven.discard(key)  # the group is empty: its proof ends here
        elif leader or members.keys() & mine.keys():
            self._proven.add(key)  # proven now: its members stay ours while it has any
        pids = {**(members if key in self._proven else {}), **mine}
        if isinstance(wrapper, int):
            pids.pop(wrapper, None)
        if group is None or found.error is not None:
            failed = errno.errorcode.get(found.error or errno.EIO, "EIO")
            return Left("unknown", pids, f"scan failed: {failed}")
        return Left("ours", pids, "processes") if pids else NOTHING_LEFT

    async def restart_ladder(self, attempt: str, group: tuple[int, str] | None) -> None:
        """Finish a restart's first reading of one open attempt before the catch-up observes it
        (spec-restart §3): where the cookie decides, the grace after the first reading's TERM
        (a full ladder when that reading failed) and the KILL of what a fresh reading finds,
        each process by itself; elsewhere the ladder on the recorded group, whose leader still
        passes its token. A group recorded under another boot gets nothing. A ladder that
        cannot confirm its KILL is one line in the log."""
        grace = (self.engine.settings or EngineSettings()).grace_term_s
        pgid, token = group or (NO_GROUP, attempt)
        if self._boots.get((pgid, token), self.boot_id) != self.boot_id:
            return  # a group recorded under another boot left nothing (DL-42 item 5)
        members = None
        if attempt in self._cookies and self.scan_available:
            members = partial(self.left, pgid, token, attempt)
        term = attempt not in self.termed
        self.termed.discard(attempt)
        try:
            await stop_ladder(pgid, token, grace, members=members, term=term, pidfd=self.pidfd)
        except OSError as exc:
            facts = self.engine.attempt_facts(attempt)
            best_effort_report(
                f"dsl41: {facts.job}.{facts.run_number}.{facts.ordinal}: what the engine that"
                f" died left was not ended: {exc}"
            )

    # -- Processes

    def stop(self, attempt: str, cause: str) -> None:
        """Ask the attempt's wrapper to stop the command (DL-576). Before the whole spec line
        reached the kernel `Launch.abort` kills the wrapper, which has launched nothing. After
        it a KILLJOB writes its `kill` line and leaves the pipe open, and every other stop
        closes the pipe. A line that cannot be written is one line in the log, and the pipe is
        closed. A restart's attempt has no wrapper of this engine: nothing is sent."""
        facts = self.engine.attempt_facts(attempt)
        facts.stop_began = self.engine.now_present(remember=False).isoformat()
        signals, facts.kill_signals = facts.kill_signals, None
        launch = facts.launch
        if launch is None:
            return
        if signals is None or not launch.spec_sent:
            launch.abort()
            return
        problem = launch.send({"kill": list(signals)})
        if problem is None:
            facts.kill_line = signals
        else:
            best_effort_report(
                f"dsl41: {facts.job}.{facts.run_number}.{facts.ordinal}: the kill line was not"
                f" written: {problem}"
            )
            launch.abort()

    def end_lost(self, attempt: str) -> None:
        """A wrapper that exited with no record and that the engine did not kill is lost. On
        Linux the processes carrying the attempt's marker are read twice, `LOST_LOOK_GAP_S`
        apart, and each one found is KILLed; off Linux nothing is looked for (DL-576). One log
        line says what was KILLed, each pid whose KILL was refused, and a look that failed with
        its error; nothing is retried or held."""
        facts = self.engine.attempt_facts(attempt)
        launch = facts.launch
        if launch is not None and launch.killed:
            return  # the engine killed it before it had its spec line: it launched nothing
        cookie = self._cookies.get(attempt)
        name = f"{facts.job}.{facts.run_number}.{facts.ordinal}"
        if cookie is None or not self.scan_available:
            best_effort_report(f"dsl41: {name}: the wrapper exited with no record")
            return
        with time_watchdog(f"scanning /proc for the processes of {attempt}"):
            first = _procid.ours(cookie)
            time.sleep(LOST_LOOK_GAP_S)
            second = _procid.ours(cookie)
        found = first.pids.keys() | second.pids.keys()
        refused: dict[int, str] = {}
        killed: set[int] = set()
        for pid in sorted(found):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue  # it ended between the look and the KILL
            except PermissionError as exc:
                refused[pid] = errno.errorcode.get(exc.errno or errno.EPERM, "EPERM")
            else:
                killed.add(pid)
        parts = [f"KILLed what carried its marker (pids {_pids(killed)})"] if killed else []
        parts += [f"pid {pid} not killed: {why}" for pid, why in refused.items()]
        failed = [look.error for look in (first, second) if look.error is not None]
        if failed:
            parts.append(
                f"the scan failed: {errno.errorcode.get(failed[0], str(failed[0]))}, so what"
                " carries its marker may be left"
            )
        if not parts:
            parts.append(
                "what carried its marker had ended" if found else "nothing carried its marker"
            )
        best_effort_report(f"dsl41: {name}: the wrapper exited with no record; " + "; ".join(parts))

    def record_outcome(self, attempt: str, outcome: AttemptOutcome) -> None:
        self.engine.record_outcome(attempt, outcome)

    # -- EngineEffects

    def journal_draining(self) -> None:
        self.engine.journal_lifecycle("draining")

    def cancel_watchers(self) -> None:
        self.engine.cancel_unobserved()

    def arm_abort_deadline(self, deadline: float) -> None:
        self.cancel_all()
        self._deadline = asyncio.get_running_loop().call_later(
            max(0.0, deadline - time.monotonic()), self.engine.post_control, "abort_deadline"
        )

    def record_clean_shutdown(self) -> None:
        self.engine.leave("clean_shutdown", ())

    def record_unclean_shutdown(self, unsettled: tuple[str, ...]) -> None:
        self.engine.leave("unclean_shutdown", unsettled)

    def journal_shutdown_during_startup(self) -> None:
        self.engine.leave("shutdown_during_startup", ())

    def exit_process(self, code: int) -> None:
        self.engine.exit_code = code
        self.engine.wake()

    def cancel_all(self) -> None:
        """Cancel the drain's deadline: the engine is torn down, or a new one is armed."""
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None
