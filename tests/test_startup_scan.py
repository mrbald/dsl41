"""The start-up function against a real engine process (DL-580): an engine killed with commands
running, and the next start on the same run root, which ends every process carrying the run
root's marker before it serves.

The engine is the CLI's, `dsl41 run`, killed with SIGKILL (`_kill_engine`). Its wrappers are
stopped first and killed after it, so their commands outlive both, as after a `kill -9` of the
engine and its wrappers; or one wrapper is left in its closed-pipe sequence. The restart's grace
is one second, the first engine's thirty, so a wrapper still in its sequence is there when the
next engine starts. Readiness comes from the processes (a pid file each writes once it is
ready), never from a fixed sleep. The scenarios read /proc and run on Linux only; the wrapper's
environment is checked on every host through the adapter.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import alive_as
from test_engine_stops import _spawned, _until
from test_engine_stops_branches import _Seen
from test_engine_stops_cookie import _live, linux_only
from test_live_engine_branches import _cli, _config, _kill_engine, _records
from test_restart import _root_id
from test_runner_lifecycle import proc_state

from dsl41 import runner_adapters, runner_procid
from dsl41.ir import lower_source
from dsl41.runner_adapters import AdapterContext, Launch, LocalCommandAdapter
from dsl41.runner_clock import RealClock
from dsl41.runner_wrapper import PAUSE_ENV

pytestmark = pytest.mark.usefixtures("cli_env")

#: the line the start-up function writes when it signalled something (`EngineStops.startup_scan`)
LINE = "dsl41: start-up scan of this run root's marker: "


def _first_only(directory: Path, name: str, body: str) -> str:
    """A job's command that runs `body` on its first run and exits 0 on every later one."""
    flag = directory / f"{name}.ran"
    script = directory / f"{name}.sh"
    script.write_text(f"if [ -e {flag} ]; then exit 0; fi\ntouch {flag}\n{body}")
    return f"exec /bin/sh {script}"


def _detached(pidfile: Path) -> str:
    """A process that leaves its group and session, writes its pid, and sleeps."""
    code = f"import os,time;os.setsid();open({str(pidfile)!r},'w').write(str(os.getpid()));time.sleep(600)"
    return f'{sys.executable} -c "{code}"'


def _pids(path: Path) -> list[int]:
    return [int(word) for word in path.read_text().split()] if path.exists() else []


def _grace(directory: Path, seconds: float) -> None:
    (directory / "run" / "engine.toml").write_text(
        f"grace_term_s = {seconds}\ngrace_kill_s = 0.5\n"
    )


def _environ(pid: int) -> list[bytes]:
    return Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")


def _end(pids: dict[int, str]) -> None:
    for pid, token in pids.items():
        if alive_as(pid, token):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


def _identities(*pids: int) -> dict[int, str]:
    found = {}
    for pid in pids:
        token = runner_procid.proc_start_token(pid)
        if token is not None:
            found[pid] = token
    return found


@linux_only
def test_an_engine_killed_with_commands_running_has_them_ended_at_the_next_start(
    short_root: Path,
) -> None:
    """DL-580: the engine and its wrappers die with five jobs' processes alive. The next start
    ends every one of them by the marker before it serves: `term` exits on TERM, `stubborn`
    ignores TERM and gets KILL after the grace, `pipe` is a pipeline of two, `escape` left its
    group and session, and `helper` is what an attempt that ended by its own record left. The
    four open attempts end `unobservable{engine_death}` and run again; `helper`'s stays its
    natural end. One log line names the pids TERM and KILL were sent to. Every pid the test
    checks is written by the process itself, never read from the scanner under test."""
    files = {job: short_root / f"{job}.pids" for job in ("term", "stubborn", "pipe", "escape")}
    helper = short_root / "helper.pid"
    jobs = {
        "term": f"echo $$ > {files['term']}\nexec sleep 600\n",
        "stubborn": f"trap '' TERM\necho $$ > {files['stubborn']}\nexec sleep 600\n",
        "pipe": (
            f"sh -c 'echo $$ >> {files['pipe']}; exec sleep 600'"
            f" | sh -c 'echo $$ >> {files['pipe']}; exec sleep 600' &\nwait\n"
        ),
        "escape": f"{_detached(files['escape'])} &\nwait\n",
        "helper": f"{_detached(helper)} &\nwhile [ ! -s {helper} ]; do sleep 0.01; done\nexit 0\n",
    }
    text = "".join(
        f"insert_job: {job}\njob_type: c\ncommand: {_first_only(short_root, job, body)}\n\n"
        for job, body in jobs.items()
    )
    path = _config(short_root, text)
    root = short_root / "run"
    _grace(short_root, 30)
    owned: dict[int, str] = {}
    named: set[int] = set()

    async def scenario() -> None:
        async with _cli(path) as (client, engine):
            for job in jobs:
                await client.event("STARTJOB", job)
            for job in ("term", "stubborn", "pipe", "escape"):
                await _spawned(root, job)
                await _until(lambda job=job: len(_pids(files[job])) == (2 if job == "pipe" else 1))
            await _until(lambda: _pids(helper))
            await _until(lambda: [b["job"] for b in _records(root, "outcome")] == ["helper"])
            named.update({*_pids(helper), *(pid for f in files.values() for pid in _pids(f))})
            owned.update(_identities(*named))  # the clean-up, before any wrapper is killed
            spawns = [
                json.loads((root / "runs" / f"{job}.1" / "1" / "spawn.json").read_text())
                for job in ("term", "stubborn", "pipe", "escape")
            ]
            wrappers = [spawn["wrapper_pid"] for spawn in spawns]
            for wrapper in wrappers:
                os.kill(wrapper, signal.SIGSTOP)
            await _until(lambda: all(proc_state(w) == "T" for w in wrappers))
            await _kill_engine(engine)
            for wrapper in wrappers:
                os.kill(wrapper, signal.SIGKILL)
            await _until(lambda: not any(_live(w) for w in wrappers))
        assert all(_live(pid) for pid in named), named  # they outlived engine and wrappers
        _grace(short_root, 1)
        async with _cli(path) as (client, _):
            # the start-up function signalled them before the engine served: its line says so
            termed, killed = _ended(short_root)
            assert named <= termed, (named, termed)
            assert set(_pids(files["stubborn"])) <= killed
            await _until(lambda: not [pid for pid in named if _live(pid)])  # then they go
            await _until(lambda: _naturals(root) == 5)  # `helper`'s and the four reruns'

    try:
        asyncio.run(scenario())
    finally:
        _end(owned)
    outcomes = _records(root, "outcome")
    first = {b["job"]: b for b in outcomes if b["attempt"] in _attempts(root, ordinal=1)}
    assert first["helper"]["outcome"] == "natural"
    for job in ("term", "stubborn", "pipe", "escape"):
        assert (first[job]["outcome"], first[job]["cause"]) == ("unobservable", "engine_death")
    reruns = sorted(b["job"] for b in _records(root, "dispatch") if b["ordinal"] == 2)
    assert reruns == ["escape", "pipe", "stubborn", "term"]


def _ended(directory: Path) -> tuple[set[int], set[int]]:
    """The pids the restarted engine's one start-up line names as sent TERM and sent KILL."""
    log = (directory / "live-engine.log").read_text()
    [line] = [x for x in log.splitlines() if x.startswith(LINE)]
    named: dict[str, set[int]] = {"TERM": set(), "KILL": set()}
    for part in line[len(LINE) :].split(" (run ids ")[0].split("; "):
        sig, _sent, _to, _pids_word, *pids = part.split()
        named[sig] = {int(pid) for pid in pids}
    return named["TERM"], named["KILL"]


def _naturals(root: Path) -> int:
    return len([b for b in _records(root, "outcome") if b["outcome"] == "natural"])


def _attempts(root: Path, *, ordinal: int) -> set[str]:
    return {b["attempt"] for b in _records(root, "dispatch") if b["ordinal"] == ordinal}


@linux_only
def test_a_wrapper_in_its_sequence_at_the_restart_is_not_signalled(
    short_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580: the command carries the marker and its wrapper carries none. The engine dies; the
    wrapper TERMs its command, which records the TERM and runs on, and the wrapper is inside its
    thirty-second grace when the next engine starts. The start-up function TERMs and KILLs the
    command and not the wrapper. The catch-up reads the spool once and finds no status: the
    attempt ended with the engine and runs again. The wrapper then records `parent lost` with
    the KILL inside `observed`, a late record that changes no outcome: once the old wrapper has
    written and the replacement has finished, each attempt has exactly one outcome."""
    pidfile, acks = short_root / "command.pid", short_root / "command.terms"
    body = (
        f"trap 'echo TERM >> {acks}' TERM\necho $$ > {pidfile}\n"
        "while :; do sleep 0.1 & wait $!; done\n"
    )
    path = _config(
        short_root, f"insert_job: j\njob_type: c\ncommand: {_first_only(short_root, 'j', body)}\n"
    )
    root = short_root / "run"
    spool = root / "runs" / "j.1" / "1"
    _grace(short_root, 30)
    owned: dict[int, str] = {}

    async def scenario() -> None:
        wrapper = None
        try:
            monkeypatch.setenv(PAUSE_ENV, "post_wait_pre_status")
            async with _cli(path) as (client, engine):
                monkeypatch.delenv(PAUSE_ENV)
                await client.event("STARTJOB")
                await _spawned(root, "j")
                await _until(lambda: _pids(pidfile))
                spawn = json.loads((spool / "spawn.json").read_text())
                wrapper, command = spawn["wrapper_pid"], spawn["command_pid"]
                owned.update(_identities(wrapper, command))
                assert not [e for e in _environ(wrapper) if e.startswith(b"DSL41_COOKIE=")]
                [carried] = [e for e in _environ(command) if e.startswith(b"DSL41_COOKIE=")]
                assert carried == f"DSL41_COOKIE={_root_id(root)}.{spawn['run_id']}".encode()
                await _kill_engine(engine)
                # the old wrapper's TERM reached the command before the next engine starts
                await _until(lambda: acks.exists() and acks.read_text().count("TERM") == 1)
            _grace(short_root, 1)
            async with _cli(path) as (client, _):
                termed, killed = _ended(short_root)  # written before the engine served
                assert command in termed and command in killed
                assert wrapper not in termed | killed
                await _until(lambda: not _live(command))
                assert _live(wrapper)  # it was not signalled
                await _until(lambda: proc_state(wrapper) == "T")  # its pause before the status
                assert not (spool / "status.json").exists()
                await _until(lambda: len(_records(root, "dispatch")) == 2)
                [before] = _records(root, "outcome")[:1]
                assert (before["outcome"], before["cause"]) == ("unobservable", "engine_death")
                os.kill(wrapper, signal.SIGCONT)
                await _until((spool / "status.json").exists)
                status = json.loads((spool / "status.json").read_text())
                assert (status["outcome"], status["cause"]) == ("terminated", "parent lost")
                assert status["observed"] == {"outcome": "signaled", "signal": signal.SIGKILL}
                await _until(lambda: _naturals(root) == 1)  # the replacement finished
                outcomes = Counter(b["attempt"] for b in _records(root, "outcome"))
                assert outcomes == Counter(_attempts(root, ordinal=1) | _attempts(root, ordinal=2))
                assert _records(root, "outcome")[0] == before  # the late record changes nothing
        finally:
            if wrapper is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)

    try:
        asyncio.run(scenario())
    finally:
        _end(owned)


def test_the_marker_is_in_the_command_s_environment_and_not_the_wrapper_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DL-580, on every host: the adapter starts the wrapper with no marker in its environment,
    and the command gets it through the spec's `env`."""
    marker = runner_procid.cookie("root", "run")
    out = tmp_path / "out"
    real = asyncio.create_subprocess_exec
    started: list[dict[str, str]] = []

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        started.append(dict(kwargs["env"]))
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner_adapters.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv(runner_procid.COOKIE_ENV, "inherited.from-the-engine")
    run_root = tmp_path / "root"
    ctx = AdapterContext(
        clock=RealClock(),
        run_root=run_root,
        run_id="5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10",
        spool=run_root / "runs" / "j.1" / "1",
        env={runner_procid.COOKIE_ENV: marker},
    )
    job = lower_source(
        f'insert_job: j\njob_type: c\ncommand: printf %s "$DSL41_COOKIE" > {out}\n'
    ).jobs["j"]
    seen = _Seen()
    asyncio.run(
        LocalCommandAdapter(grace_seconds=1.0).observe(job, 1, ctx, Launch(seen, ctx.spool))
    )
    assert seen.names() == ["spawn", "status"]
    [env] = started
    assert runner_procid.COOKIE_ENV not in env
    assert out.read_text() == marker
