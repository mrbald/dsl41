"""DL-586: the setting `engine.job_exec`, the `exec` test and SEND_SIGNAL end to end.

With the setting off, every command is composed as before and SEND_SIGNAL is refused, naming
the setting. With it on, a command that is one program by its absolute path with plain
arguments is composed as `exec COMMAND`, so the program is the job's process, and SEND_SIGNAL
writes one `signal` line to the attempt's wrapper, which sends the signals to that process.
The engine waits for each command's own acknowledgement (`tests/armed.py`), never for
`spawn.json` alone, and asserts the order things were recorded in, never elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from armed import armed_mark
from reload_fixtures import prepare_estate, write_config
from store_surgery import rows
from test_engine_stops import GRACE, _finish, _until, _wrapper_stopped
from typer.testing import CliRunner

from dsl41 import main_config as main
from dsl41 import runner_adapters as adapters
from dsl41.ast_jil import parse_file
from dsl41.cli import app
from dsl41.ir import ExecSpec, lower_catalog, lower_source
from dsl41.oracle import Oracle
from dsl41.oracle_state import Event
from dsl41.reload_plan import reread
from dsl41.runner import Engine
from dsl41.runner_adapters import FileWatcherAdapter, LocalCommandAdapter
from dsl41.runner_admission import AdmissionRefused, Envelope, fresh_event
from dsl41.runner_clock import RealClock
from dsl41.runner_config import RuntimeProfile
from dsl41.runner_startup import start_run
from dsl41.runner_update import UpdateRequest
from dsl41.runtime_policy import MAX_SEND_SIGNALS, exec_command, not_exec, send_signals

CORPUS = Path(__file__).parent / "corpus"
USR1, USR2 = int(signal.SIGUSR1), int(signal.SIGUSR2)


# ------------------------------------------------------------------ the exec test

#: Commands the test accepts: one program by its absolute path with plain arguments.
ACCEPTED = (
    "/bin/sleep 60",
    "/opt/app/bin/load.sh",
    "  /opt/app/bin/load.sh\t--date=2026-11-30 a,b key:value user@host 50% +x -v",
    '"/opt/My App/load.sh" "two words" plain',
    "'/opt/My App/load.sh' 'literal $HOME; | & > * ~ # \\ `x`'",
    '/opt/app/bin/run $RUN_DATE ${FEED} "$HOME/in" "${A}-b" x$Y/z',
    "/bin/x=1 a=b",
    "/bin/echo 'é' \"é\"",
)

#: Commands the test refuses, by the class the rule names.
REFUSED: dict[str, tuple[str, ...]] = {
    "empty": ("", "   ", "\t"),
    "bare name": ("sleep 60", "load.sh x", "true"),
    "first word a variable": ("$APP_HOME/bin/x.sh", "${APP}/x", '"$APP/x"'),
    "relative path": ("bin/load.sh", "./load.sh", "../x/load.sh"),
    "quote before the slash": ('""/bin/x', "''/bin/x", '"x"/bin'),
    "list": ("/bin/a; /bin/b", "/bin/a && /bin/b", "/bin/a || /bin/b", "/bin/a &"),
    "pipeline": ("/bin/a | /bin/b", "/bin/a |& /bin/b"),
    "redirection": ("/bin/a > /tmp/x", "/bin/a 2>&1", "/bin/a < /tmp/in", "/bin/a >>x"),
    "here-document": ("/bin/cat <<EOF", "/bin/cat <<<word"),
    "subshell": ("(/bin/a)", "/bin/a (x)", "/bin/a {x}"),
    "substitution": (
        "/bin/echo $(date)",
        "/bin/echo `date`",
        '/bin/echo "$(date)"',
        '/bin/echo "`date`"',
        "/bin/echo ${X:-y}",
        '/bin/echo "${X#y}"',
        "/bin/echo $((1+1))",
        "/bin/echo <(x)",
    ),
    "special parameter": (
        "/bin/echo $1",
        "/bin/echo $@",
        "/bin/echo $$",
        '/bin/echo "$?"',
        "/bin/echo $#",
        "/bin/echo $",
        '/bin/echo "cost $5"',
        "/bin/echo $-",
    ),
    "glob": ("/bin/ls *.csv", "/bin/ls ?", "/bin/ls [ab]", "/bin/ls {a,b}"),
    "tilde": ("/bin/ls ~", "/bin/ls ~/x", "/bin/ls a~"),
    "comment": ("/bin/a # note", "/bin/a #"),
    "escape": ("/bin/echo a\\ b", '/bin/echo "a\\b"', "/bin/echo \\$HOME"),
    "assignment": ("X=1 /bin/a", "A=b"),
    "newline": ("/bin/a\n/bin/b", "/bin/a 'x\ny'", "/bin/a\r", '/bin/a "x\ny"'),
    "unbalanced quotes": ("/bin/echo 'x", '/bin/echo "x', "'/bin/x"),
    "other characters": ("/bin/a !x", "/bin/a é", "/bin/a ^x"),
    "NUL": ("/bin/a\x00", "/bin/a '\x00'", '/bin/a "\x00"'),
}

#: Every command of the design attack on the test. The first set is refused. The second is
#: accepted: their differences under `exec` are the stated limits (a profile's EXIT, ERR,
#: DEBUG and signal traps and its trace do not apply to the program; a signal death is
#: TERMINATED; SHLVL can be one lower).
ATTACK_REFUSED = (
    "$ROOT/bin/true",
    "scripts/export-release-inputs.sh",
    "./scripts/export-release-inputs.sh",
    "-x/bin/app",
    "%bin/app",
    "$ROOT/bin/echo ok",
    "$MY_PATH/myscript.sh",
    "date",
    "backup",
    "work 60",
    "bin/cat",
    "cat",
)
ATTACK_ACCEPTED = (
    "/usr/bin/false",
    "/bin/echo ok",
    "/bin/sh -c 'echo READY; /bin/sleep 0.2'",
    "/usr/bin/printenv SHLVL",
    "/usr/bin/printf '<%s>\\n' $X $Y \"$Y\"",
    "/nonexistent/dsl41_advisor",
    "/etc/hosts",
    "/usr/bin/perl -MPOSIX -e 'kill 15, POSIX::getpid()'",
    '/usr/bin/env "$MY_PATH/myscript.sh" "$RUN_DATE"',
    '/usr/bin/ksh -c "a | b"',
)


@pytest.mark.parametrize("command", ACCEPTED + ATTACK_ACCEPTED)
def test_the_exec_test_accepts_a_program_by_its_path_with_plain_arguments(command: str) -> None:
    assert exec_command(command)
    assert not_exec(True, command) is None


@pytest.mark.parametrize(
    "command",
    [pytest.param(c, id=f"{kind}-{i}") for kind, cs in REFUSED.items() for i, c in enumerate(cs)]
    + [pytest.param(c, id=f"attack-{i}") for i, c in enumerate(ATTACK_REFUSED)],
)
def test_the_exec_test_refuses_everything_else(command: str) -> None:
    assert not exec_command(command)
    assert not_exec(True, command) == "command"


@pytest.mark.parametrize("command", ACCEPTED[:2] + REFUSED["bare name"])
def test_with_the_setting_off_no_command_is_composed_with_exec(command: str) -> None:
    assert not_exec(False, command) == "setting"


@pytest.mark.parametrize(
    "value,valid",
    [
        ([USR1], True),
        ((USR1, USR2, USR1), True),
        ([int(signal.SIGKILL)], True),
        ([USR1] * MAX_SEND_SIGNALS, True),
        ([USR1] * (MAX_SEND_SIGNALS + 1), False),
        ([], False),
        ([0], False),
        ([-1], False),
        ([99999], False),
        ([True], False),
        (["10"], False),
        ([signal.SIGUSR1], False),  # a plain integer is the contract; the door converts
        ("10", False),
        (None, False),
    ],
)
def test_a_signal_list_is_one_to_sixty_four_supported_positive_signals(
    value: Any, valid: bool
) -> None:
    if valid:
        assert send_signals(value) == tuple(value)
    else:
        with pytest.raises(ValueError, match="SEND_SIGNAL requires a list of 1 to 64"):
            send_signals(value)


@pytest.mark.parametrize(
    "signals,valid",
    [([USR1], True), ([signal.SIGUSR1, USR2], True), ([], False), ([1.0], False), (None, False)],
)
def test_the_door_holds_a_send_signal_to_its_schema(signals: Any, valid: bool) -> None:
    payload = {"job": "j"} | ({} if signals is None else {"signals": signals})
    event = Event(at=datetime(2026, 1, 1), kind="SEND_SIGNAL", payload=payload)
    if valid:
        owned = fresh_event(event)
        assert owned.payload["signals"] == [int(n) for n in signals]
        assert all(type(n) is int for n in owned.payload["signals"])
    else:
        with pytest.raises(AdmissionRefused, match="SEND_SIGNAL payload.signals") as raised:
            fresh_event(event)
        assert raised.value.code == "invalid_argument"


def test_the_oracle_takes_send_signal_as_a_no_op() -> None:
    """DL-586: no state moves, nothing wakes, nothing is emitted and no revision moves."""
    catalog = lower_source("insert_job: j\njob_type: c\ncommand: /bin/true\n")
    oracle = Oracle(catalog)
    at = datetime(2026, 1, 1)
    oracle.feed(Event(at=at, kind="STARTJOB", payload={"job": "j"}))
    before = (
        oracle.store.job["j"].model_copy(),
        oracle.store.revision("job:j"),
        len(oracle.trace()),
    )
    with oracle.batch(at) as batch:
        batch.feed(Event(at=at, kind="SEND_SIGNAL", payload={"job": "j", "signals": [USR1]}))
    assert batch.emitted == [] and batch.revisions == {}
    after = (oracle.store.job["j"], oracle.store.revision("job:j"), len(oracle.trace()))
    assert after == before


# ------------------------------------------------------------------ the composition


def _corpus_commands() -> list[tuple[str, Any]]:
    """Every CMD job of the corpus files that lower, by file and name."""
    jobs = []
    for path in sorted(CORPUS.glob("*.jil")):
        if path.name == "sem31_xor.jil":  # the one file that does not lower, on purpose
            continue
        for name, job in lower_catalog([parse_file(path)]).jobs.items():
            if isinstance(job.exec_, ExecSpec):
                jobs.append((f"{path.name}:{name}", job))
    return jobs


def _composed(tmp_path: Path, job: Any, *, job_exec: bool, site: str | None = None) -> str:
    ctx = adapters.AdapterContext(
        clock=RealClock(),
        run_root=tmp_path,
        spool=tmp_path / "runs" / str(uuid.uuid4()),
        paths={"std_in_file": None, "std_out_file": "/dev/null", "std_err_file": "/dev/null"},
        site_profile=site,
        job_exec=job_exec,
    )
    _, spec = adapters._build_run_spec(job, 1, ctx, grace_seconds=0)
    return str(spec["command"])


def test_with_the_setting_off_every_corpus_command_is_composed_as_before(tmp_path: Path) -> None:
    """DL-586: the setting's default composes the line DL-492 composed, byte for byte, for
    every command of the corpus, with and without profiles."""
    jobs = _corpus_commands()
    assert len(jobs) > 50
    site = "/etc/site profile"
    for _, job in jobs:
        parts = [f". {shlex.quote(site)} || exit $?"]
        if job.exec_.profile is not None:
            parts.append(f". {shlex.quote(job.exec_.profile)} || exit $?")
        assert _composed(tmp_path, job, job_exec=False, site=site) == "; ".join(
            [*parts, job.exec_.command]
        )
        assert _composed(tmp_path, job, job_exec=False) == "; ".join(
            [*parts[1:], job.exec_.command]
        )


def test_with_the_setting_on_only_an_accepted_command_is_prefixed(tmp_path: Path) -> None:
    jobs = _corpus_commands()
    for _, job in jobs:
        before = _composed(tmp_path, job, job_exec=False)
        after = _composed(tmp_path, job, job_exec=True)
        command = job.exec_.command
        if exec_command(command):
            assert after == before[: len(before) - len(command)] + "exec " + command
        else:
            assert after == before
    # the corpus has both kinds, so each branch is exercised on its own commands
    verdicts = {exec_command(job.exec_.command) for _, job in jobs}
    assert verdicts == {True, False}


# ------------------------------------------------------------------ the CLI

runner = CliRunner()


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    "value,valid",
    [
        (str(USR1), True),
        (f"{USR1},{USR2},{USR1}", True),
        ("9", True),
        (None, False),
        ("", False),
        ("0", False),
        ("99999", False),
        ("USR1", False),
        (f"{USR1},,{USR2}", False),
        (f"{USR1}, {USR2}", False),
    ],
)
def test_sendevent_send_signal_requires_k(
    monkeypatch: pytest.MonkeyPatch, value: str | None, valid: bool
) -> None:
    """DL-586: `-k` and `-J` are both required, as the vendor's sendevent has them; `-k` is
    a comma-separated list of positive signals the host supports, with no rule about its
    last one. The vendor's name is the event's own."""
    from dsl41 import cli_control
    from dsl41.runner_control import versioned

    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(cli_control, "_pinned_read", lambda *a: ("b", 1))
    monkeypatch.setattr(
        cli_control, "_mutate", lambda path, request: requests.append(versioned(request))
    )
    args = ["sendevent", "-E", "send_signal", "-J", "j"] + ([] if value is None else ["-k", value])
    result = runner.invoke(app, [*args, "--socket", "/nowhere/control.sock"])
    assert result.exit_code == (0 if valid else 2), result.output
    if valid:
        assert value is not None
        [request] = requests
        assert (request["verb"], request["payload"]) == (
            "SEND_SIGNAL",
            {"job": "j", "signals": [int(n) for n in value.split(",")]},
        )
    else:
        assert requests == []
        if value is None:
            assert "SEND_SIGNAL requires -k" in result.output


@pytest.mark.usefixtures("cli_env")
def test_sendevent_send_signal_without_a_job_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from dsl41 import cli_control

    monkeypatch.setattr(cli_control, "_pinned_read", lambda *a: pytest.fail("read"))
    result = runner.invoke(
        app, ["sendevent", "SEND_SIGNAL", "-k", str(USR1), "--socket", "/nowhere/control.sock"]
    )
    assert result.exit_code == 2 and "SEND_SIGNAL addresses a job by name" in result.output


# ------------------------------------------------------------------ the engine


def _program(directory: Path, name: str) -> tuple[str, Path, Path, Path]:
    """A script by its absolute path that traps USR1, records each one and runs on. It writes
    its pid and then its armed mark once the trap is set. Returns the command, the mark, the
    log of received signals and the pid file."""
    log, pid, mark = (
        directory / f"{name}.log",
        directory / f"{name}.pid",
        armed_mark(directory, name),
    )
    script = directory / f"{name}.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"trap 'echo USR1 >> {log}' USR1\n"
        f"echo $$ > {pid}.tmp && mv {pid}.tmp {pid}\n"
        f"touch {mark}\n"
        "while :; do /bin/sleep 0.05; done\n"
    )
    script.chmod(0o755)
    command = str(script)
    assert exec_command(command), command  # a plain path, so the test reads as intended
    return command, mark, log, pid


def _profile(directory: Path) -> Path:
    """A job profile that sets an EXIT trap, so a shell that sources it stays the job's
    process unless the command is composed with `exec`. Measured: bash 4.4 and dash stay
    after a plain profile, bash 5.2 replaces itself after one, and each of them stays after
    a profile that sets a trap."""
    path = directory / "trap.profile"
    path.write_text("trap 'true' EXIT\n")
    return path


def _start(run_root: Path, text: str, *, job_exec: bool, job_shell: str | None = None) -> Engine:
    return start_run(
        lower_source(text),
        run_root,
        clock=RealClock(),
        adapters={
            "CMD": LocalCommandAdapter(grace_seconds=GRACE.grace_term_s),
            "FW": FileWatcherAdapter(),
        },
        hold_open=True,
        settings=GRACE,
        launched=RuntimeProfile(job_exec=job_exec, job_shell=job_shell),
    )


def _signal(engine: Engine, job: str, *signals: int) -> Any:
    key = f"job:{job}"
    event = Event(
        at=engine.clock.now(), kind="SEND_SIGNAL", payload={"job": job, "signals": list(signals)}
    )
    envelope = Envelope(
        request_id=str(uuid.uuid4()), expect={key: engine.oracle.store.revision(key)}
    )
    return engine.submit(event, envelope)


async def _refused(engine: Engine, job: str) -> AdmissionRefused:
    try:
        await _signal(engine, job, USR1)
    except AdmissionRefused as exc:
        return exc
    raise AssertionError(f"SEND_SIGNAL of {job} was admitted")


def _running(engine: Engine, job: str) -> bool:
    view = engine.attempt_view(job)
    return view is not None and view["state"] == "RUNNING"


def _kinds(run_root: Path, kind: str) -> list[dict[str, Any]]:
    return [body for _, k, body in rows(run_root) if k == kind]


async def _sendevent(socket: Path, *args: str) -> tuple[int, str]:
    cli = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "dsl41",
        "sendevent",
        "-E",
        "SEND_SIGNAL",
        *args,
        "--socket",
        str(socket),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await cli.communicate()
    assert cli.returncode is not None
    return cli.returncode, output.decode()


def test_a_signal_reaches_the_program_which_runs_on_and_one_it_does_not_handle_ends_it(
    short_root: Path, owned_processes: None
) -> None:
    """DL-586: with `engine.job_exec` on, the script runs as `exec SCRIPT`, so its pid is the
    leader's. The job has a profile that sets an EXIT trap and runs under bash, so without
    `exec` the shell would stay the leader (the next test shows it), and the pid check tells
    the two compositions apart. `sendevent -E SEND_SIGNAL -J j -k USR1` writes one `signal`
    line; the script's
    trap records the signal, and the job and its attempt stay RUNNING with nothing recorded.
    A signal the script does not handle ends it: the wrapper records `signaled`, and the job
    is TERMINATED (E8)."""
    from test_runner_control import _control_call

    from dsl41.runner_control import ControlServer, command

    root = short_root / "run"
    script, mark, log, pidfile = _program(short_root, "prog")
    profile = _profile(short_root)
    lines: list[dict[str, Any]] = []
    send = adapters.Launch.send

    async def scenario() -> None:
        engine = _start(
            root,
            f"insert_job: j\njob_type: c\ncommand: {script}\nprofile: {profile}\n",
            job_exec=True,
            job_shell="/bin/bash",
        )
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            for bad in ([], [0], [True], "10", None):
                request = command(
                    "SEND_SIGNAL",
                    {"job": "j"} | ({} if bad is None else {"signals": bad}),
                    key="job:j",
                    revision=engine.oracle.store.revision("job:j"),
                    baseline_id=engine.baseline_id,
                )
                answer = await _control_call(server.path, request)
                assert (answer["code"], answer["refused"]) == ("invalid_argument", True), answer
            unknown = command(
                "SEND_SIGNAL",
                {"job": "nope", "signals": [USR1]},
                key="job:nope",
                revision=0,
                baseline_id=engine.baseline_id,
            )
            answer = await _control_call(server.path, unknown)
            assert answer["code"] == "unknown_job", answer
            code, output = await _sendevent(server.path, "-J", "j", "-k", str(USR1))
            assert code == 0, output
            await _until(lambda: log.exists() and log.read_text().splitlines() == ["USR1"])
            assert engine.oracle.store.job["j"].status == "RUNNING" and _running(engine, "j")
            spawn = json.loads((root / "runs/j.1/1/spawn.json").read_text())
            assert int(pidfile.read_text()) == spawn["command_pid"] == spawn["command_pgid"]
            assert _kinds(root, "outcome") == []
            code, output = await _sendevent(server.path, "-J", "j", "-k", str(USR2))
            assert code == 0, output
            await _until(lambda: bool(_kinds(root, "outcome")))
            status = json.loads((root / "runs/j.1/1/status.json").read_text())
            assert (status["outcome"], status["signal"]) == ("signaled", USR2)
            await _until(lambda: engine.oracle.store.job["j"].status == "TERMINATED")
            assert log.read_text().splitlines() == ["USR1"]
        finally:
            try:
                await server.close()
            finally:
                await _finish(engine, loop)

    def counted(self: adapters.Launch, line: dict[str, Any]) -> str | None:
        lines.append(dict(line))
        return send(self, line)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(adapters.Launch, "send", counted)
        asyncio.run(scenario())
    assert lines == [{"signal": [USR1]}, {"signal": [USR2]}]
    inputs = [body for body in _kinds(root, "input") if body.get("kind") == "SEND_SIGNAL"]
    assert [i["payload"] for i in inputs] == [
        {"job": "j", "signals": [USR1]},
        {"job": "j", "signals": [USR2]},
    ]


def test_without_exec_a_shell_that_sourced_a_profile_stays_the_leader(
    tmp_path: Path, owned_processes: None
) -> None:
    """DL-586: the same job as above with the setting off. The shell stays the job's process
    and the script runs as its child, so a signal to the leader would reach the shell: the
    attempt is refused, naming the setting."""
    root = tmp_path / "run"
    script, mark, _, pidfile = _program(tmp_path, "prog")
    profile = _profile(tmp_path)

    async def scenario() -> AdmissionRefused:
        engine = _start(
            root,
            f"insert_job: j\njob_type: c\ncommand: {script}\nprofile: {profile}\n",
            job_exec=False,
            job_shell="/bin/bash",
        )
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            return await _refused(engine, "j")
        finally:
            await _finish(engine, loop)

    refusal = asyncio.run(scenario())
    spawn = json.loads((root / "runs/j.1/1/spawn.json").read_text())
    assert int(pidfile.read_text()) != spawn["command_pid"]
    assert refusal.code == "not_exec_composed" and "engine.job_exec" in str(refusal)


@pytest.mark.parametrize("stop", ["KILLJOB", "STATUS"])
def test_a_stop_after_a_buffered_signal_line_reaches_the_wrapper_s_stop_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_processes: None, stop: str
) -> None:
    """DL-575, DL-586: the wrapper is frozen after it wrote `spawn.json`, and the pipe is full,
    so the SEND_SIGNAL line stands in the engine's buffer. A later stop, a KILLJOB's `kill`
    line or a terminal status's closed pipe, still reaches the wrapper: the readable spawn
    record latched the spec's delivery, so the stop never takes the path of a wrapper that
    launched nothing. Continued, the wrapper reads the lines, runs its stop sequence and the
    command ends."""
    from dsl41.runner_wrapper import PAUSE_ENV

    root = tmp_path / "run"
    script, mark, _, pidfile = _program(tmp_path, "prog")

    async def scenario() -> tuple[adapters.Launch, int]:
        with monkeypatch.context() as paused:
            paused.setenv(PAUSE_ENV, "post_record")
            engine = _start(root, f"insert_job: j\njob_type: c\ncommand: {script}\n", job_exec=True)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            run_id = engine.attempt_view("j")["run_id"]  # type: ignore[index]
            launch = engine.attempt_facts(run_id).launch
            assert launch is not None and launch.proc is not None
            assert launch.lifeline is not None
            wrapper = launch.proc.pid
            await _until(lambda: _wrapper_stopped(wrapper))
            # one blank line, which the wrapper ignores, larger than any pipe: the rest waits
            # in the transport's buffer, ahead of the signal line
            launch.lifeline.write(b" " * (1 << 20) + b"\n")
            assert launch.lifeline.transport.get_write_buffer_size() > 0
            assert (await _signal(engine, "j", USR1)).decision == "applied"
            assert launch.lifeline.transport.get_write_buffer_size() > 0
            payload = {"job": "j"} | ({"status": "TERMINATED"} if stop == "STATUS" else {})
            engine.inject(Event(at=engine.clock.now(), kind=stop, payload=payload))
            await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
            assert not launch.killed
            os.kill(wrapper, signal.SIGCONT)
            await _until(lambda: bool(_kinds(root, "outcome")))
            return launch, int(pidfile.read_text())
        finally:
            if wrapper is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)
            await _finish(engine, loop)

    launch, pid = asyncio.run(scenario())
    assert not launch.killed
    status = json.loads((root / "runs/j.1/1/status.json").read_text())
    cause = "kill requested" if stop == "KILLJOB" else "parent lost"
    assert (status["outcome"], status["cause"]) == ("terminated", cause)
    assert status["observed"]["outcome"] == "signaled"
    [ended] = _kinds(root, "outcome")
    assert (ended["outcome"], ended["cause"]) == ("stopped", "oracle_kill")
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.usefixtures("cli_env")
def test_a_rehearsal_refuses_send_signal_for_it_has_no_process(tmp_path: Path) -> None:
    """DL-586: a rehearsal runs no wrapper, so a valid SEND_SIGNAL of a started job finds no
    running attempt; the engine refuses it and the rehearsal fails, naming the refusal."""
    jil, scenario = tmp_path / "a.jil", tmp_path / "s.json"
    jil.write_text("insert_job: j\njob_type: c\ncommand: /bin/true\n")
    scenario.write_text(
        json.dumps(
            {
                "events": [
                    {"at": "2026-01-01T00:00:00", "kind": "STARTJOB", "payload": {"job": "j"}},
                    {
                        "at": "2026-01-01T00:01:00",
                        "kind": "SEND_SIGNAL",
                        "payload": {"job": "j", "signals": [USR1]},
                    },
                ],
                "adapter": {"park": ["j"]},
            }
        )
    )
    result = runner.invoke(
        app,
        ["rehearse", str(jil), "--scenario", str(scenario), "--start", "2026-01-01T00:00:00"],
    )
    assert result.exit_code == 1, result.output
    assert "refused SEND_SIGNAL" in result.output
    assert (
        "job_not_running: SEND_SIGNAL: j is not running: no attempt of its current run is running"
        in result.output
    )


def test_a_jil_command_quoted_whole_loses_its_quotes_and_a_quoted_part_keeps_them(
    tmp_path: Path,
) -> None:
    """DL-586, authoring: a `command:` value wholly inside double quotes is read without them,
    so the program word ends at the space; quoting the part that holds the space keeps the
    path whole through lowering and into the composed script."""
    whole = lower_source('insert_job: a\njob_type: c\ncommand: "/opt/My App/load.sh"\n')
    part = lower_source("insert_job: b\njob_type: c\ncommand: /opt/'My App'/load.sh EU\n")
    assert _composed(tmp_path, whole.jobs["a"], job_exec=True) == "exec /opt/My App/load.sh"
    assert _composed(tmp_path, part.jobs["b"], job_exec=True) == "exec /opt/'My App'/load.sh EU"


def test_each_refusal_has_its_code_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_processes: None
) -> None:
    """DL-586: refused before admission, nothing logged and no line written: a job that is
    unknown, a box, a file watcher, a job with no attempt, an attempt whose spawn record was
    not seen yet (its wrapper frozen before it), a stop of that attempt in progress, and a
    command that is not one program by its path."""
    from dsl41.runner_wrapper import PAUSE_ENV

    root = tmp_path / "run"
    command, _, log, _ = _program(tmp_path, "held")
    text = (
        "insert_job: box\njob_type: b\n\n"
        "insert_job: watch\njob_type: f\nwatch_file: /nonexistent/dsl41/in\n\n"
        "insert_job: idle\njob_type: c\ncommand: /bin/true\n\n"
        "insert_job: bare\njob_type: c\ncommand: sleep 30\n\n"
        f"insert_job: held\njob_type: c\ncommand: {command}\n"
    )
    lines: list[dict[str, Any]] = []
    send = adapters.Launch.send

    def counted(self: adapters.Launch, line: dict[str, Any]) -> str | None:
        lines.append(dict(line))
        return send(self, line)

    monkeypatch.setattr(adapters.Launch, "send", counted)

    async def scenario() -> dict[str, AdmissionRefused]:
        with monkeypatch.context() as paused:
            paused.setenv(PAUSE_ENV, "post_spawn_pre_record")
            engine = _start(root, text, job_exec=True)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        wrapper = None
        refusals: dict[str, AdmissionRefused] = {}
        try:
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "held"}))
            await _until(lambda: engine.attempt_view("held") is not None)
            run_id = engine.attempt_view("held")["run_id"]  # type: ignore[index]
            launch = engine.attempt_facts(run_id).launch
            assert launch is not None
            await _until(lambda: launch.proc is not None and _wrapper_stopped(launch.proc.pid))
            assert launch.proc is not None
            wrapper = launch.proc.pid
            engine.startup_env.pop(PAUSE_ENV)
            for job in ("nope", "box", "watch", "idle", "held"):
                refusals[job] = await _refused(engine, job)
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "bare"}))
            await _until(lambda: _running(engine, "bare"))
            refusals["bare"] = await _refused(engine, "bare")
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "held"}))
            await _until(lambda: engine.attempts.state(run_id) == "STOPPING")
            refusals["stopping"] = await _refused(engine, "held")
            os.kill(wrapper, signal.SIGCONT)
            await _until(lambda: not engine.attempts.knows(run_id))
        finally:
            if wrapper is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)
            await _finish(engine, loop)
        return refusals

    refusals = asyncio.run(scenario())
    assert {job: refusal.code for job, refusal in refusals.items()} == {
        "nope": "unknown_job",
        "box": "not_a_command",
        "watch": "not_a_command",
        "idle": "job_not_running",
        "held": "job_not_running",
        "bare": "not_exec_composed",
        "stopping": "stop_in_progress",
    }
    assert "is a box" in str(refusals["box"]) and "is a file watcher" in str(refusals["watch"])
    assert "put the command in a script" in str(refusals["bare"])
    assert [line for line in lines if "signal" in line] == []
    assert not log.exists()
    assert [b for b in _kinds(root, "input") if b.get("kind") == "SEND_SIGNAL"] == []


def test_an_update_that_turns_the_setting_on_admits_the_next_launch_only(
    short_root: Path, owned_processes: None
) -> None:
    """DL-586: with the setting off, SEND_SIGNAL is refused, naming the setting. An update that
    turns it on stops nothing and changes no job definition; the attempt that runs was
    composed without `exec` and is still refused. The next launch is composed with `exec` and
    takes the signal."""
    from dsl41.runner_control import ControlServer

    estate_dir = short_root / "estate"
    command, mark, log, _ = _program(short_root, "prog")
    write_config(estate_dir)
    (estate_dir / "jobs.jil").write_text(f"insert_job: j\njob_type: c\ncommand: {command}\n")
    root = short_root / "run"
    stopped: list[str] = []

    async def scenario() -> None:
        estate = prepare_estate(estate_dir)
        engine = start_run(
            estate.catalog,
            root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=GRACE.grace_term_s)},
            hold_open=True,
            settings=GRACE,
            source_capture=main.encoded_parts(estate),
            launched=main.profile_of(estate),
        )
        assert engine.profile is not None and not engine.profile.job_exec
        server = ControlServer(engine, root / "control.sock")
        await server.start()
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        original = engine.update.stop_attempt
        engine.update.stop_attempt = lambda job, cause: (stopped.append(job), original(job, cause))  # type: ignore[method-assign]
        try:
            engine.inject(Event(at=engine.clock.now(), kind="FORCE_STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            code, output = await _sendevent(server.path, "-J", "j", "-k", str(USR1))
            assert code == 2 and "engine.job_exec" in output and "not_exec_composed" in output
            write_config(estate_dir, engine='machine_policy = "local-eligible"\njob_exec = true\n')
            plan = reread(
                engine.update.live(), root / "plans", candidate=prepare_estate(estate_dir)
            )
            assert (plan.stop, plan.plan.changed, plan.plan.unchanged) == ((), (), ("j",))
            answer = await engine.request_update(
                UpdateRequest(plan.token, engine.config_rev, engine.baseline_id, "on")
            )
            assert answer.applied is not None
            await answer.applied
            assert engine.profile.job_exec and _running(engine, "j")
            refusal = await _refused(engine, "j")
            assert refusal.code == "not_exec_composed" and "engine.job_exec" in str(refusal)
            engine.inject(Event(at=engine.clock.now(), kind="KILLJOB", payload={"job": "j"}))
            await _until(lambda: engine.oracle.store.job["j"].status == "TERMINATED")
            await _until(lambda: engine.attempt_view("j") is None)
            mark.unlink()
            engine.inject(Event(at=engine.clock.now(), kind="FORCE_STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            result = await _signal(engine, "j", USR1)
            assert result.decision == "applied"
            await _until(lambda: log.exists() and log.read_text().splitlines() == ["USR1"])
            assert engine.oracle.store.job["j"].run_number == 2
        finally:
            try:
                await server.close()
            finally:
                await _finish(engine, loop)

    asyncio.run(scenario())
    assert stopped == []
    applied = [b for b in _kinds(root, "config") if b.get("event") == "applied" and "token" in b]
    assert [(a["rev"], a["changed"], a["stopped"]) for a in applied] == [(2, [], [])]


def test_a_signal_line_that_cannot_be_written_is_one_log_line_and_the_job_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """DL-586: a `signal` line whose write fails, the wrapper gone at that moment, is one line
    in the engine's log. The decision stands, nothing is retried, and the attempt is not
    stopped for it."""
    root = tmp_path / "run"
    script, mark, log, _ = _program(tmp_path, "prog")
    monkeypatch.setattr(adapters.Launch, "send", lambda self, line: "the wrapper's pipe is closed")

    async def scenario() -> Any:
        engine = _start(root, f"insert_job: j\njob_type: c\ncommand: {script}\n", job_exec=True)
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
            await _until(mark.exists)
            await _until(lambda: _running(engine, "j"))
            result = await _signal(engine, "j", USR1)
            assert _running(engine, "j")
            return result
        finally:
            await _finish(engine, loop)

    result = asyncio.run(scenario())
    assert result.decision == "applied"
    assert "j.1.1: the signal line was not written: the wrapper's pipe is closed" in (
        capsys.readouterr().err
    )
    assert not log.exists()
