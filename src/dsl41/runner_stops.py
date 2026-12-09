"""The engine's side of the attempt and engine lifecycle tiers (spec-wiring 2b, DL-426).

`runner_attempts` holds the two tiers and asks the world for what they need through two
protocols, `Processes` and `EngineEffects`. `EngineStops` is the engine's implementation of
both. `Observer` turns one attempt's adapter reports into the attempt tier's observations.

A running attempt is stopped only through its wrapper (DL-576). A KILLJOB writes one `kill`
line with its signals on the wrapper's pipe; every other stop closes the pipe; a wrapper that
has not got its whole spec line is killed (`Launch.release`, DL-575). The engine sends no
signal to the command and reads no `/proc` for it: the attempt ends when its wrapper exits,
and nothing is looked for after that.

The engine reads `/proc` in two places only, on Linux, both for the marker the engine puts in
its command's environment (`DSL41_COOKIE`), each with two scans `LOOK_GAP_S` apart and a plain
`os.kill`. A wrapper that exits with no record and was not killed by the engine is lost: what
carries its attempt's marker is KILLed (`end_lost`). At an engine start on a run root with a
store, before it serves, what carries the run root's marker is ended: TERM, the grace, KILL
(`startup_scan`, DL-580).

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
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from dsl41 import runner_procid as _procid
from dsl41.engine_charts import AttemptOutcome
from dsl41.runner_adapters import Launch, SpoolRecord
from dsl41.runner_admission import AdmissionRefused
from dsl41.runner_config import EngineSettings
from dsl41.runner_journal import best_effort_report
from dsl41.time_watchdog import time_watchdog

if TYPE_CHECKING:  # annotation only
    from dsl41.runner import Engine

#: The gap between the two scans of one look for the processes carrying a marker: a process
#: inside an `exec` at one scan is very unlikely to be inside one at both (DL-576, DL-580).
LOOK_GAP_S: Final = 0.05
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
    #: The outcome is a spool observation of an open attempt at its catch-up step (DL-593).
    reconciled: bool = False


class Observer:
    """One attempt's adapter reports, posted to the attempt tier under its run id. A record's
    dropped time field and a record that does not read are each one line in the engine's log
    (DL-582)."""

    def __init__(self, stops: EngineStops, run_id: str) -> None:
        self.stops = stops
        self.run_id = run_id

    def spawn_recorded(self, spawn: SpoolRecord) -> None:
        assert spawn.record is not None  # the adapter posts a readable record only
        self._report(spawn.lines(self._name()))
        self.stops.engine.attempts.spawn_recorded(
            self.run_id, spawn.record, dropped=spawn.dropped_fields
        )

    def status_recorded(self, status: SpoolRecord) -> None:
        """A dropped `ended_at` is reported with what the outcome made of it: the journal's
        time for a completion, unknown for an interruption, nothing for a late record."""
        assert status.record is not None  # the adapter posts a readable record only
        name = self._name()
        ended = self.stops.engine.attempts.status_recorded(
            self.run_id, status.record, dropped=status.dropped_fields
        )
        self._report(status.lines(name, None if ended is None else ended.kind))

    def record_refused(self, read: SpoolRecord) -> None:
        """A file that does not read gives no outcome: a refused status reads as no record, and
        a refused `spawn.json` costs the start time and the pid (docs/wrapper-protocol.md ss3,
        DL-582)."""
        self._report([read.refusal(self._name())])

    def spawn_failed(self, error: str) -> None:
        self.stops.engine.attempts.spawn_failed(self.run_id, error)

    def wrapper_exited(self, spawn: Mapping[str, Any] | None) -> None:
        self.stops.engine.attempts.wrapper_exited(self.run_id, spawn)

    def _name(self) -> str:
        facts = self.stops.engine.attempt_facts(self.run_id)
        return f"{facts.job}.{facts.run_number}.{facts.ordinal}"

    @staticmethod
    def _report(lines: Iterable[str]) -> None:
        for line in lines:
            best_effort_report(line)


def _pids(pids: Iterable[int]) -> str:
    return " ".join(str(pid) for pid in sorted(pids)) or "?"


def _errname(number: int | None) -> str:
    return errno.errorcode.get(number or errno.EIO, str(number))


def _signal_each(pids: Iterable[int], sig: int) -> tuple[set[int], dict[int, str]]:
    """Send `sig` to each pid with a plain `os.kill`: the pids it reached, and each pid whose
    signal failed with its error's name. A pid that is gone (ESRCH) is neither."""
    sent: set[int] = set()
    failed: dict[int, str] = {}
    for pid in sorted(pids):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue  # it ended between the look and the signal
        except OSError as exc:
            failed[pid] = _errname(exc.errno)
        else:
            sent.add(pid)
    return sent, failed


class EngineStops:
    """`Processes` and `EngineEffects` for one engine (module docstring)."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        #: the marker is read from /proc on Linux; elsewhere nothing is looked for (DL-576)
        self.scan_available = sys.platform.startswith("linux")
        #: the drain's deadline, while one is armed
        self._deadline: asyncio.TimerHandle | None = None

    # -- the start-up function (DL-580)

    async def startup_scan(
        self,
        *,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> dict[int, str]:
        """End every process that carries this run root's marker, before the engine serves
        (DL-580). A look is two scans `LOOK_GAP_S` apart, and their union: nothing found,
        nothing is waited for. Else each one gets TERM. The grace polls a scan every
        `LOOK_GAP_S`, a sleep never asking for more than what is left of `grace_term_s`; it ends
        early when two polls in a row find nothing, and at its end KILL goes to the union of
        its last two polls, a second taken at once when the first used up the grace. A scan that fails never counts as finding nothing. One log line
        names the pids the TERM and the KILL were sent to; each signal that failed is one more
        line, and each distinct scan error is one line, once. Nothing is held or retried. It
        asks nothing about attempts: an open attempt's command, a helper an ended attempt left
        and a process of an attempt the store does not know are ended alike. Answers every pid
        a scan found, with the run id its marker names, for a quarantine's note (spec-restart
        §7). Off Linux it does nothing and answers none."""
        if not self.scan_available:
            return {}
        prefix = f"{self.engine.root_id}."
        grace = (self.engine.settings or EngineSettings()).grace_term_s
        #: every pid a scan found, with its run id, and each distinct failed scan's line
        seen: dict[int, str] = {}
        failures: dict[str, None] = {}

        def look() -> _procid.Ours:
            with time_watchdog("scanning /proc for the processes of this run root"):
                found = _procid.ours(prefix)
            seen.update(found.pids)
            if found.error is not None:
                failures.setdefault(
                    "dsl41: a scan of /proc for this run root's processes failed:"
                    f" {_errname(found.error)}, so what carries its marker may be left"
                )
            return found

        def empty(found: _procid.Ours | None) -> bool:
            return found is not None and not found.pids and found.error is None

        first = look()
        await sleep(LOOK_GAP_S)
        found = first.pids.keys() | look().pids.keys()
        termed: set[int] = set()
        killed: set[int] = set()
        refused: list[str] = []
        if found:
            termed, failed = _signal_each(found, signal.SIGTERM)
            refused += [f"pid {pid}: TERM not sent: {why}" for pid, why in failed.items()]
            deadline = clock() + grace
            before: _procid.Ours | None = None
            now = look()
            while not (empty(before) and empty(now)):
                left = deadline - clock()
                if left <= 0:
                    if before is None:
                        # the grace ended at its first poll: its pair comes with no sleep
                        before, now = now, look()
                    assert before is not None
                    last = now.pids.keys() | before.pids.keys()
                    killed, failed = _signal_each(last, signal.SIGKILL)
                    refused += [f"pid {pid}: KILL not sent: {why}" for pid, why in failed.items()]
                    break
                await sleep(min(LOOK_GAP_S, left))
                before, now = now, look()
        if termed or killed:
            parts = [f"TERM sent to pids {_pids(termed)}"] if termed else []
            parts += [f"KILL sent to pids {_pids(killed)}"] if killed else []
            runs = ", ".join(sorted({seen[pid] for pid in termed | killed}))
            best_effort_report(
                f"dsl41: start-up scan of this run root's marker: {'; '.join(parts)}"
                f" (run ids {runs})"
            )
        for line in [*(f"dsl41: {why}" for why in refused), *failures]:
            best_effort_report(line)
        return seen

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

    def signal_refusal(self, job: str) -> AdmissionRefused | None:
        """Why a SEND_SIGNAL of `job` is refused, or None when its line goes to the job's
        attempt (DL-586). The engine's writer asks in the span that does not yield before the
        line is written, so the answer holds for the write. Admitted only for a command job
        whose current attempt is RUNNING, its spawn record seen, and whose command was composed
        with `exec`, as its launch recorded; neither the catalog nor the setting is read for
        that, since both can change while the attempt runs."""
        engine = self.engine
        job_ir = engine.oracle.catalog.jobs.get(job)
        if job_ir is None:
            return AdmissionRefused(f"SEND_SIGNAL: job {job!r} is unknown", code="unknown_job")
        if job_ir.job_type != "CMD":
            # PENDING: Q19c -- the vendor's answer for a box is not documented; refused
            return AdmissionRefused(
                f"SEND_SIGNAL: {job} is a {'box' if job_ir.job_type == 'BOX' else 'file watcher'};"
                " only a command job's process takes a signal",
                code="not_a_command",
            )
        view = engine.attempt_view(job)
        if view is not None and view["state"] == "STOPPING":
            return AdmissionRefused(
                f"SEND_SIGNAL: a stop of {job}'s attempt is in progress", code="stop_in_progress"
            )
        launch = None if view is None else engine.attempt_facts(view["run_id"]).launch
        if view is None or view["state"] != "RUNNING" or launch is None:
            # PENDING: Q19b -- the vendor's answer for a job not running is not documented;
            # refused
            return AdmissionRefused(
                f"SEND_SIGNAL: {job} is not running: no attempt of its current run is running",
                code="job_not_running",
            )
        if launch.not_exec == "setting":
            return AdmissionRefused(
                f"SEND_SIGNAL: {job}'s attempt was launched with the setting engine.job_exec"
                " off, so the engine cannot know that a signal reaches its program: without"
                " exec the shell may remain the job's process; turn the setting on and the"
                " next launch takes signals",
                code="not_exec_composed",
            )
        if launch.not_exec == "command":
            return AdmissionRefused(
                f"SEND_SIGNAL: {job}'s command is not a program by its path with plain"
                " arguments, so the engine cannot know that a signal reaches its program; put"
                " the command in a script and name the script by its absolute path",
                code="not_exec_composed",
            )
        return None

    def send_signal(self, job: str, signals: Iterable[int]) -> None:
        """Write a SEND_SIGNAL's `signal` line to the attempt `signal_refusal` admitted: the
        wrapper sends each signal to the command's process, its leader, in order, and stops
        nothing; what a signal does is the program's. Nothing is recorded and nothing waits; a line that cannot be written
        is one line in the log (DL-586)."""
        view = self.engine.attempt_view(job)
        assert view is not None  # admitted by `signal_refusal` in the same span
        facts = self.engine.attempt_facts(view["run_id"])
        assert facts.launch is not None
        problem = facts.launch.send({"signal": list(signals)})
        if problem is not None:
            best_effort_report(
                f"dsl41: {facts.job}.{facts.run_number}.{facts.ordinal}: the signal line was not"
                f" written: {problem}"
            )

    def end_lost(self, attempt: str) -> None:
        """A wrapper that exited with no record and that the engine did not kill is lost. On
        Linux the processes carrying the attempt's marker are read twice, `LOOK_GAP_S`
        apart, and each one found is KILLed; off Linux nothing is looked for (DL-576). One log
        line says what was KILLed, each pid whose KILL was refused, and a look that failed with
        its error; nothing is retried or held."""
        facts = self.engine.attempt_facts(attempt)
        launch = facts.launch
        if launch is not None and launch.killed:
            return  # the engine killed it before it had its spec line: it launched nothing
        cookie = facts.env.get(_procid.COOKIE_ENV)
        name = f"{facts.job}.{facts.run_number}.{facts.ordinal}"
        if cookie is None or not self.scan_available:
            best_effort_report(f"dsl41: {name}: the wrapper exited with no record")
            return
        with time_watchdog(f"scanning /proc for the processes of {attempt}"):
            first = _procid.ours(cookie)
            time.sleep(LOOK_GAP_S)
            second = _procid.ours(cookie)
        found = first.pids.keys() | second.pids.keys()
        killed, refused = _signal_each(found, signal.SIGKILL)
        parts = [f"KILLed what carried its marker (pids {_pids(killed)})"] if killed else []
        parts += [f"pid {pid} not killed: {why}" for pid, why in refused.items()]
        failed = [look.error for look in (first, second) if look.error is not None]
        if failed:
            parts.append(
                f"the scan failed: {_errname(failed[0])}, so what carries its marker may be left"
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
