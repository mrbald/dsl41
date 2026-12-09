"""The control-plane verbs: what an operator says to a RUNNING engine (DL-137).

`sendevent` and `query` speak the ss10 control protocol over the run root's socket
(docs/control-protocol.md); `ui` and `serve` attach the ss11 TUI to it. Every verb is a client
and holds no engine state.

The four mutation exit codes (0/2/3/4) are DL-92's and are read in `cli_common.command_outcome`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import typer

from dsl41.cli_common import (
    check_control_socket,
    command_outcome,
    control_socket_error,
    import_tui_or_exit_2,
    read_header_of,
    refuse,
)
from dsl41.oracle_state import FAILED
from dsl41.cli_output import OutputStyle, status_lines
from dsl41.runner_access import REQUIRED_TIER, Tier
from dsl41.runner_procid import ProcessIdentity


# ------------------------------------------------------------ the control plane
#
# Exit codes: 0 a clean answer (an `ok` response), 2 the command never reached the engine
# (unreachable socket, unreadable answer, refusal). `run`'s 1 belongs to the engine. `off-hold-all`
# is the one aggregate: its 1 means "some per-job decision was not applied", with the detail on the
# per-job lines (DL-181).
#
# `sendevent` splits 2 further (S3), because a command can fail in three ways that call for three
# next moves (DL-92): 2 is REFUSED (nothing admitted, nothing logged), 3 is REJECTED (a decision,
# with an index; the world moved) and 4 is UNKNOWN (no decision arrived; it may yet apply). No
# other verb uses 3 or 4.


def _control_roundtrip(socket_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Exit-code shell around runner_control.roundtrip (DL-78): a failed READ is exit 2.

    Reads only; a MUTATION takes `cli_common.command_outcome`."""
    from dsl41.runner_control import ControlClientError, roundtrip

    try:
        return roundtrip(socket_path, request)
    except ControlClientError as exc:
        raise typer.Exit(refuse(control_socket_error(socket_path, exc))) from exc


def _answer_or_exit(response: dict[str, Any]) -> None:
    """Print one control answer as compact JSON (sort_keys, no indent) and exit on its `ok`
    flag (DL-178h)."""
    import json as json_mod

    typer.echo(json_mod.dumps(response, sort_keys=True))
    raise typer.Exit(0 if response.get("ok") else 2)


def _mutate(socket_path: Path, request: dict[str, Any]) -> None:
    """`sendevent`'s exit: one concurrency-model ss6 command envelope, its outcome as this
    process's status. The ladder is `cli_common.command_outcome` (DL-92, DL-137)."""
    raise typer.Exit(command_outcome(socket_path, request))


SOCKET_OPT = typer.Option(
    ...,
    "--socket",
    "-S",
    envvar="DSL41_SOCKET",
    readable=False,
    help="The engine's control socket, <run-root>/control.sock.",
)


_BASELINE_PIN_HELP = (
    "Use this baseline id instead of reading it. An exact retry needs the"
    " baseline the original carried; the CLI prints it before sending."
)
_ACTOR_PIN_HELP = (
    "Reuse the original claimed actor for exact recovery. This is logged metadata;"
    " the socket still authenticates the current OS principal."
)


def _pinned_read(
    socket_path: Path, key: str, expect: int | None, baseline: str | None
) -> tuple[str, int]:
    """The concurrency-model ss6 read header's `baseline_id` and the current revision of `key`,
    with each pin replacing its own read value (DL-217).

    The fingerprint covers the revision and the baseline, so an id carried back alone after
    either moved is a collision, not a retry. Unpinned values are read as before. The
    read narrows the race to one round trip and cannot remove it; whoever looked at a status page
    and then acts should pass --expect with the revision they looked at."""
    from dsl41.runner_control import read_for, revision_in

    response = _control_roundtrip(socket_path, read_for(key))
    header = read_header_of(response)
    if header is None:
        raise typer.Exit(2)
    current = revision_in(response, key)
    return (header if baseline is None else baseline, current if expect is None else expect)


def _kill_override(value: str) -> list[int]:
    from dsl41.runtime_policy import RuntimePolicySettings

    parts = value.split(",")
    if any(not part.isascii() or not part.isdigit() for part in parts):
        raise ValueError("-k requires a comma-separated numeric signal list ending in 9")
    return list(
        RuntimePolicySettings.model_validate(
            {"kill_signals": [int(part) for part in parts]}
        ).kill_signals
    )


def _signal_list(value: str) -> list[int]:
    """SEND_SIGNAL's `-k`: the signals, comma-separated, in order (DL-586)."""
    from dsl41.runtime_policy import send_signals

    parts = value.split(",")
    if any(not part.isascii() or not part.isdigit() for part in parts):
        raise ValueError("-k requires a comma-separated numeric signal list")
    return list(send_signals([int(part) for part in parts]))


#: The vendor's event names for the events dsl41 names without the `JOB_` prefix. `sendevent`
#: sends dsl41's name, so the engine, the journal and every reply carry it (runner-design ss10).
VENDOR_EVENT_NAMES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "JOB_ON_ICE": "ON_ICE",
        "JOB_OFF_ICE": "OFF_ICE",
        "JOB_ON_HOLD": "ON_HOLD",
        "JOB_OFF_HOLD": "OFF_HOLD",
        "JOB_ON_NOEXEC": "ON_NOEXEC",
        "JOB_OFF_NOEXEC": "OFF_NOEXEC",
    }
)


def sendevent(
    event: str | None = typer.Argument(
        None,
        metavar="[EVENT]",
        help="The event, here or as -E EVENT, once."
        " One of STARTJOB, FORCE_STARTJOB, KILLJOB, SEND_SIGNAL, ON_ICE, OFF_ICE,"
        " ON_HOLD, OFF_HOLD, ON_NOEXEC, OFF_NOEXEC, DISARM, RELEASE_RESOURCE,"
        " CLEAR_SCHEDULE_FAULT, SET_GLOBAL, CHANGE_STATUS. The vendor's names "
        + ", ".join(VENDOR_EVENT_NAMES)
        + " send the same events as the names without JOB_. DISARM clears the"
        " job's armed latch and does nothing else. RELEASE_RESOURCE frees the"
        " resource units a job still holds after its run ended. SEND_SIGNAL sends"
        " the -k signals to the running job's program, which the engine.job_exec"
        " setting makes its process; it stops nothing, and what a signal does is the"
        " program's.",
    ),
    event_option: list[str] | None = typer.Option(
        None,
        "--event",
        "-E",
        metavar="EVENT",
        help="The event, as the vendor's sendevent -E takes it. Given once.",
    ),
    socket_path: Path = SOCKET_OPT,
    job: str = typer.Option(
        None, "--job", "-J", help="Target job. Needed by the job events and CHANGE_STATUS."
    ),
    status: str = typer.Option(None, "--status", "-s", help="CHANGE_STATUS: the new status."),
    global_kv: str = typer.Option(
        None,
        "--global",
        "-G",
        help="SET_GLOBAL: NAME=value. Spaces around the name and the value are dropped."
        " The value DELETE, in capitals, deletes the global.",
    ),
    exit_code: int = typer.Option(None, "--exit-code", help="CHANGE_STATUS: exit code to record."),
    kill_signals: str | None = typer.Option(
        None,
        "-k",
        help="KILLJOB: ordered numeric signals, comma-separated, ending in 9."
        " SEND_SIGNAL, required: ordered numeric signals, comma-separated.",
    ),
    expect: int = typer.Option(
        None,
        "--expect",
        help="The state_rev you read for the target with 'query status' or"
        " 'query global'. The event is rejected if the target moved since."
        " Without it, the command reads the revision first, which narrows"
        " the race to one round trip. For SET_GLOBAL, 0 means the global"
        " must not exist yet.",
    ),
    request_id: str = typer.Option(
        None,
        "--request-id",
        help="Retry the event that carried this id instead of sending a"
        " new one. An exact retry, same id and same values, is answered"
        " from the original decision and applies nothing twice. It is the"
        " only safe answer to exit 4. Give it with the --expect and"
        " --baseline the CLI printed; other values make a different"
        " request, which is refused. Without it a fresh id is generated.",
    ),
    baseline: str = typer.Option(None, "--baseline", help=_BASELINE_PIN_HELP),
    actor: str = typer.Option(None, "--claimed-actor", help=_ACTOR_PIN_HELP),
) -> None:
    """Send an AutoSys-style event to a running engine.

    Every event names the revision it was composed against, and the
    engine answers with one of four decisions, each with its own exit
    code:

      0  Applied.
      2  Refused. The request was not admitted and nothing was logged.
         Fix it and send it again. A refused retry says nothing about
         the original it retries: that one may have applied, and stderr
         prints what it decided.
      3  Rejected. The target changed between your read and the write.
         The rejection is in the log. Re-read, then decide again;
         resending the same request loses the same race.
      4  Unknown. No decision arrived. The event may still be admitted
         and about to apply. Re-read. If you must send it again, repeat
         the same arguments with the --request-id, --expect and
         --baseline printed on stderr.

    Before the first write, one stderr line prints those retry values.
    Keep it: with the original arguments, it is everything a safe retry
    needs.
    """
    # Design: runner-design ss10, concurrency-model ss6, control-protocol
    # ss3, DL-217
    from dsl41.runner_admission import addressed_key
    from dsl41.runner_clock import EngineError
    from dsl41.runner_control import claimed_actor, command

    # one event per call, given once: positionally or as one -E; a repeated -E is refused
    given = ([] if event is None else [event]) + list(event_option or ())
    if len(given) != 1:
        raise typer.Exit(refuse("give the event once: as EVENT or as -E EVENT"))
    verb = given[0].upper()
    verb = VENDOR_EVENT_NAMES.get(verb, verb)
    payload: dict[str, Any] = {}
    if kill_signals is not None:
        if verb not in ("KILLJOB", "SEND_SIGNAL"):
            raise typer.Exit(refuse("-k is valid only for KILLJOB and SEND_SIGNAL"))
        try:
            if verb == "KILLJOB":
                payload["kill_signals"] = _kill_override(kill_signals)
            else:
                payload["signals"] = _signal_list(kill_signals)
        except ValueError as exc:
            raise typer.Exit(refuse(exc)) from exc
    elif verb == "SEND_SIGNAL":
        # the vendor's sendevent requires -k and -J for SEND_SIGNAL (DL-586)
        raise typer.Exit(refuse("SEND_SIGNAL requires -k with its signals"))
    if job is not None:
        payload["job"] = job
    if status is not None:
        payload["status"] = status.upper()
    if global_kv is not None:
        # the vendor ignores leading and trailing spaces in the name and the value (SEM-08)
        name, sep, value = (part.strip(" ") for part in global_kv.partition("="))
        if not sep or not name:
            raise typer.Exit(refuse('--global expects "NAME=value"'))
        payload["name"], payload["value"] = name, value
    if exit_code is not None:
        payload["exit_code"] = exit_code
    try:
        key = addressed_key(verb, payload)
    except EngineError as exc:
        raise typer.Exit(refuse(exc)) from exc
    baseline_id, revision = _pinned_read(socket_path, key, expect, baseline)
    request = command(
        verb,
        payload,
        key=key,
        revision=revision,
        baseline_id=baseline_id,
        request_id=request_id,
        claimed_actor=claimed_actor() if actor is None else actor,
    )
    _mutate(socket_path, request)


def off_hold_all(
    socket_path: Path = SOCKET_OPT,
    dry_run: bool = typer.Option(False, "--dry-run", help="List the held jobs and send nothing."),
) -> None:
    """Take every held job off hold in one sweep.

    One status read selects the held jobs and supplies the revision
    each OFF_HOLD is composed against. A job that changed in between is
    rejected with its own printed decision. Taking an idle manual job or box
    off hold leaves it ready for a later STARTJOB.

    Each job gets a fresh request id, so the sweep as a whole cannot be
    retried. The pre-send line and any exit-4 advice name each job's
    exact retry as a single 'sendevent OFF_HOLD --job <name>' with that
    job's values.

    Exit codes: 0 every release applied; 1 some per-job decision did not
    apply (each job's answer is printed with sendevent's 0, 2, 3 or 4
    meaning); 2 the status read failed and nothing was sent.
    """
    # Design: DL-180, control-protocol ss3, DL-158, SEM-21, DL-217
    import shlex

    from dsl41.runner_admission import addressed_key
    from dsl41.runner_control import claimed_actor, command, revision_in

    response = _control_roundtrip(socket_path, {"cmd": "status"})
    header = read_header_of(response)
    if header is None:
        raise typer.Exit(2)
    baseline = header
    rows = response.get("jobs", {})
    # on_hold is the job-verb latch, NOT DL-94's held run-state in the same row; the sweep is named
    # for the event it sends and its scope (DL-423)
    held = sorted(name for name, row in rows.items() if row.get("on_hold"))
    if not held:
        typer.echo("no jobs held")
        raise typer.Exit(0)
    if dry_run:
        for name in held:
            typer.echo(name)
        raise typer.Exit(0)
    all_applied = True
    for name in held:
        payload = {"job": name}
        key = addressed_key("OFF_HOLD", payload)
        request = command(
            "OFF_HOLD",
            payload,
            key=key,
            revision=revision_in(response, key),
            baseline_id=baseline,
            request_id=None,
            claimed_actor=claimed_actor(),
        )
        typer.echo(f"-- {name}")
        retry_command = (
            f"sendevent OFF_HOLD --job {shlex.quote(name)} --socket {shlex.quote(str(socket_path))}"
        )
        if command_outcome(socket_path, request, retry_command=retry_command) != 0:
            all_applied = False
    raise typer.Exit(0 if all_applied else 1)


#: how often `engine stop --wait` looks for the engine's end
STOP_POLL_S = 0.2

engine_app = typer.Typer(
    no_args_is_help=True,
    help="Act on the engine process itself.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


@engine_app.command("stop")
def engine_stop(
    socket_path: Path = SOCKET_OPT,
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Wait for the connected engine process to exit when its peer pid is available."
        " Without a connection or peer pid, probe leader.lock. An engine still starting gets"
        " the stop as soon as it serves; one not running (the lock free) counts as stopped."
        " Socket-group users who may stop the engine can confirm its exit with a peer pid.",
    ),
) -> None:
    """Drain the running engine, as SIGTERM does.

    The engine stops admitting mutations (they are refused with
    engine_draining), asks every running job to stop (TERM, then KILL
    after the grace), records how each ended, and exits 0. A second
    stop moves the drain's deadline to now. This is the systemd unit's
    ExecStop, with --wait. It needs the adm tier when an access map is
    armed.

    Exit codes: 0 the engine took the stop (with --wait: and exited, or
    no engine holds the run root); 2 the engine refused it, could not
    be reached, or the stop was delivered but --wait could not confirm
    the exit.
    """
    # Design: spec-drain, docs/control-protocol.md ss2
    import json as json_mod

    from dsl41.runner_control import ControlClientError, roundtrip

    peer: list[ProcessIdentity | None] | None = [] if wait else None
    try:
        response = roundtrip(socket_path, {"cmd": "engine_stop"}, peer=peer)
    except ControlClientError as exc:
        if not wait or exc.delivered or isinstance(exc.__cause__, PermissionError):
            raise typer.Exit(refuse(control_socket_error(socket_path, exc, stop=True))) from exc
        retried = _stop_once_reachable(socket_path, peer=peer)
        if retried is None:
            typer.echo(f"engine not running: {exc}")
            return
        response = retried
    except OSError as exc:
        raise typer.Exit(refuse(exc)) from exc
    typer.echo(json_mod.dumps(response, sort_keys=True))
    if not response.get("ok"):
        raise typer.Exit(2)
    if wait:
        assert peer
        if peer[-1] is None:
            _wait_for_lock_exit(socket_path)
        else:
            _wait_for_exit(peer[-1])


def _stop_once_reachable(
    socket_path: Path, *, peer: list[ProcessIdentity | None] | None = None
) -> dict[str, Any] | None:
    """`--wait` with no socket to answer: a free `leader.lock` means no engine, so None; a held
    one means an engine still starting, so the stop is sent again every poll until it is
    delivered. A send that may have arrived is an unknown outcome and exits 2."""
    import time

    from dsl41.runner_control import ControlClientError, roundtrip

    while True:
        if not _stop_lock_held(socket_path, delivered=False):
            return None
        time.sleep(STOP_POLL_S)
        try:
            return roundtrip(socket_path, {"cmd": "engine_stop"}, peer=peer)
        except ControlClientError as exc:
            if exc.delivered or isinstance(exc.__cause__, PermissionError):
                raise typer.Exit(refuse(control_socket_error(socket_path, exc, stop=True))) from exc
        except OSError as exc:
            raise typer.Exit(refuse(exc)) from exc


def _stop_lock_held(socket_path: Path, *, delivered: bool) -> bool:
    """The fallback probe names the lock and whether a stop was sent (DL-496)."""
    lock_path = socket_path.parent / "leader.lock"
    try:
        return _lock_held(lock_path)
    except PermissionError as exc:
        outcome = "the stop was delivered, but" if delivered else "no stop was sent and"
        raise typer.Exit(
            refuse(
                f"dsl41: {outcome} --wait cannot confirm the exit because "
                f"{lock_path} is not readable to this user"
            )
        ) from exc


def _wait_for_lock_exit(socket_path: Path) -> None:
    """A delivered stop with no peer pid can confirm only lock release (DL-496)."""
    import time

    while _stop_lock_held(socket_path, delivered=True):
        time.sleep(STOP_POLL_S)


def _wait_for_exit(process: ProcessIdentity) -> None:
    """Wait for the connected engine's exit, after store close and lock release (DL-496)."""
    import time

    while process.alive():
        time.sleep(STOP_POLL_S)


def _lock_held(path: Path) -> bool:
    """Whether another process holds `path`'s flock. A shared probe, released at once, takes
    nothing from a waiting engine."""
    import fcntl
    import os

    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def ui(
    socket_path: Path = SOCKET_OPT,
    web_principal: str | None = typer.Option(None, "--web-principal", hidden=True),
) -> None:
    """Open the terminal UI against a running engine.

    The UI shows the jobs table, an explain pane with each condition
    atom's truth, the log tail and a sendevent console. It is a client
    of the control socket only: quitting detaches the viewer and leaves
    the run alone. 'run --ui' is different; there the terminal owns the
    run.

    Exit codes: 0 the viewer quit; 2 a bad person, denied status,
    missing ui extra or unreachable socket (DL-499).
    """
    # Design: ss11
    import json

    from dsl41.runner_access import validate_person

    person = None
    if web_principal is not None:
        try:
            person = validate_person(json.loads(web_principal))
        except (ValueError, RecursionError) as exc:
            raise typer.Exit(refuse(f"invalid web principal: {exc}")) from exc
    runner_tui = import_tui_or_exit_2()
    check_control_socket(socket_path)
    app = runner_tui.RunnerApp(socket_path, person=person)
    app.run()
    if app.return_code:
        # textual's fatal-error path returns normally with return_code set
        # (app.py _handle_exception): a crashed TUI must not exit 0
        raise typer.Exit(app.return_code)


def _import_textual_serve_or_exit_2():
    """Guarded textual-serve import (runner-design ss11/ss14): textual-serve is the [ui] extra's
    other half and spawns one app subprocess per browser session."""
    try:
        from textual_serve.server import Server
    except ModuleNotFoundError as exc:
        raise typer.Exit(
            refuse("`serve` needs the optional [ui] extra: pip install 'dsl41[ui]'")
        ) from exc
    return Server


def serve(
    socket_path: Path = SOCKET_OPT,
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind address. Keep the loopback default unless a proxy or"
        " tunnel provides authentication.",
    ),  # ss11
    port: int = typer.Option(8000, "--port", help="Bind port."),
) -> None:
    """Serve the terminal UI in a web browser.

    Each browser session gets its own 'dsl41 ui' process against the
    same running engine. The server has no authentication of its own.
    Keep it on loopback, or put a proxy or tunnel in front; see the
    README's deployment notes.

    Exit codes: 2 the ui extra is not installed, the socket cannot be
    reached, or the address cannot be bound. Otherwise it serves until
    interrupted.
    """
    # Design: ss11
    import shlex
    import sys

    server_cls = _import_textual_serve_or_exit_2()
    check_control_socket(socket_path)
    command = f"{shlex.quote(sys.executable)} -m dsl41 ui --socket {shlex.quote(str(socket_path))}"
    try:
        server_cls(command, host=host, port=port).serve()
    except OSError as exc:
        raise typer.Exit(refuse(exc, prefix=f"serve {host}:{port}")) from exc


def _brief_flags(row: dict[str, object]) -> str:
    """The --brief flags column, I/H/N/A in the TUI's fixed order, from the same tuple (DL-68,
    DL-145)."""
    from dsl41.runner_control import status_flags

    return status_flags(row)


#: the read verbs this surface forwards, derived from `runner_access.REQUIRED_TIER` (DL-152); the
#: argument's HELP is derived from them (DL-145).
_QUERY_VERBS: tuple[str, ...] = tuple(
    verb for verb, tier in REQUIRED_TIER.items() if tier is Tier.READ
)
_QUERY_PREDICATES: dict[str, frozenset[str]] = {
    "is-success": frozenset({"SUCCESS"}),
    "is-failed": FAILED,
}


def _stream_subscribe(socket_path: Path, request: dict[str, Any]) -> None:
    """`query subscribe`: print the ack, then journal records, until the engine hangs up or the
    operator interrupts.

    Presentation only (DL-172): `runner_control.subscribe_lines` owns the protocol, including the
    DL-151 rule that a refusal ack does NOT close the connection. `ControlClientError` is the
    engine's own refusal text, printed as-is; `OSError` is a transport failure, prefixed with the
    socket (DL-78).

    The stream ends at the operator's interrupt (exit 0), or at the engine (exit 2): a hangup, or
    an answer line such as a backfill refusal (control-protocol ss5, DL-267). Exit 2 names the
    `--since` to resume from: the last `seq` printed, or the ack's cursor when none was."""
    from dsl41.runner_control import (
        ControlClientError,
        StreamLineTooLong,
        resume_cursor,
        subscribe_lines,
    )

    cursor: int | None = None
    streaming = False  # the first line is the ack: a refusal before it is not an end
    try:
        for line in subscribe_lines(socket_path, request):
            typer.echo(line)
            streaming = True
            cursor = resume_cursor(line, cursor)
    except StreamLineTooLong as exc:
        raise typer.Exit(refuse(exc)) from exc  # no hint: the same cursor meets it again
    except ControlClientError as exc:
        if not streaming:
            raise typer.Exit(refuse(exc)) from exc
        raise typer.Exit(refuse(f"{exc} ({_resume_hint(cursor)})")) from exc
    except OSError as exc:
        why = (
            f"control socket {socket_path}: {exc} ({_resume_hint(cursor)})"
            if streaming
            else control_socket_error(socket_path, exc)
        )
        raise typer.Exit(refuse(why)) from exc
    except KeyboardInterrupt:
        return
    raise typer.Exit(refuse(f"the engine closed the subscribe stream ({_resume_hint(cursor)})"))


def _resume_hint(cursor: int | None) -> str:
    if cursor is None:  # an engine that sent no cursor: the reader's own is all there is
        return "resubscribe with --since set to the last seq you read"
    return f"resubscribe with --since {cursor}"


#: The entries `query transitions` asks for when it names no `--limit`.
_PAGE: Final = 50

#: The queries that page with `--limit` and `--cursor`.
_PAGED: Final = ("transitions", "history")


def _check_paging(
    verb: str,
    since: bool,
    name: bool,
    transition: str | None,
    limit: int | None,
    cursor: bool,
    forward: bool,
) -> None:
    """Refuse, by name, a paging option given to a query that does not page, and an option of
    another query given to `transitions` or `history`: none is ignored."""
    given = {
        "--transition": transition is not None,
        "--limit": limit is not None,
        "--cursor": cursor,
        "--forward": forward,
    }
    for option, there in given.items():
        if there and option in ("--transition", "--forward") and verb != "transitions":
            raise typer.Exit(refuse(f"{option} applies to transitions only"))
        if there and verb not in _PAGED:
            raise typer.Exit(refuse(f"{option} applies to transitions and history"))
    if verb in _PAGED and since:
        raise typer.Exit(refuse(f"--since applies to trace and subscribe; {verb} takes --cursor"))
    if verb in _PAGED and name:
        raise typer.Exit(refuse("--name applies to global and globals"))


def _transitions_request(
    transition: str | None, limit: int | None, cursor: str | None, forward: bool
) -> dict[str, Any]:
    """The `transitions` fields of `query transitions`: newest first unless `--forward`."""
    fields: dict[str, Any] = {
        "direction": "forward" if forward else "backward",
        "limit": _PAGE if limit is None else limit,
    }
    if transition is not None:
        fields["transition"] = transition
    if cursor is not None:
        seq, _, n = cursor.partition(":")
        if not all(part.isascii() and part.isdigit() for part in (seq, n)):
            raise typer.Exit(refuse(f"--cursor {cursor!r} is not SEQ:N, two integers"))
        fields["cursor"] = [int(seq), int(n)]
    return fields


def _history_request(job: str | None, limit: int | None, cursor: str | None) -> dict[str, Any]:
    """The `history` fields of `query history`: the server's page size unless `--limit`
    (DL-540)."""
    if job is None:
        raise typer.Exit(refuse("history requires --job"))
    fields: dict[str, Any] = {}
    if limit is not None:
        fields["limit"] = limit
    if cursor is not None:
        try:
            if not (cursor.isascii() and cursor.isdigit()):
                raise ValueError(cursor)
            fields["cursor"] = int(cursor)
        except ValueError:  # a number past the interpreter's digit limit too
            raise typer.Exit(refuse(f"--cursor {cursor[:40]!r} is not a run number")) from None
    return fields


def query(
    ctx: typer.Context,
    what: str = typer.Argument(
        ...,
        metavar="WHAT",
        help="One of " + ", ".join([*_QUERY_VERBS, *_QUERY_PREDICATES]) + ".",
    ),
    job_arg: str | None = typer.Argument(
        None, metavar="JOB", help="status: show this job in full."
    ),
    socket_path: Path = SOCKET_OPT,
    style: OutputStyle = typer.Option(OutputStyle.focused, "--style", help="status text layout."),
    job: str = typer.Option(
        None,
        "--job",
        "-J",
        help=(
            "status: only this job. explain, spec, deps, is-success, is-failed: the job to query."
            " transitions: only this job's entries. history: the job whose past runs to read."
        ),
    ),
    name: list[str] = typer.Option(
        None, "--name", "-N", help="global, globals: the global to read. Repeatable."
    ),
    since: int = typer.Option(
        None, "--since", help="trace, subscribe: only records after this sequence number."
    ),
    brief: bool = typer.Option(
        False,
        "--brief",
        help="status: the neutral table, including per-job revisions.",
    ),  # DL-66
    json_output: bool = typer.Option(
        False, "--json", help="status: the complete UTC JSON response instead of local-time text."
    ),
    transition: str = typer.Option(
        None, "--transition", help="transitions: only entries of this transition."
    ),
    limit: int = typer.Option(
        None,
        "--limit",
        min=0,
        help=(
            f"transitions: at most this many entries (default {_PAGE})."
            " history: at most this many runs (default 20)."
        ),
    ),
    cursor: str = typer.Option(
        None,
        "--cursor",
        metavar="SEQ:N|RUN",
        help=(
            "transitions: continue after (with --forward) or before this entry key SEQ:N."
            " history: continue below this run number."
        ),
    ),
    forward: bool = typer.Option(
        False, "--forward", help="transitions: page oldest first instead of newest first."
    ),
) -> None:
    """Read status, traces, explanations and more from a running engine.

    The queries are listed under WHAT below. subscribe streams journal
    records as JSON lines until interrupted, and exits 2 if the engine
    closes the stream first; resubscribe with --since.

    is-success and is-failed print the job's current status and exit 0
    when it matches (SUCCESS for is-success; FAILURE or TERMINATED for
    is-failed), and 1 when it does not. They are for scripts, like
    'systemctl is-active'.

    status, global and globals report the state_rev of each named
    entity. That is the value 'sendevent --expect' is composed from.
    global reports an unset name at revision 0 rather than leaving it
    out.

    Exit codes: 0 answered; 1 is-success or is-failed did not match; 2 an
    unknown query, a missing option, an engine that refused or could
    not be reached, or a subscribe stream the engine closed.
    """
    # Design: runner-design ss10, ss11, DL-65, concurrency-model ss6
    verb = what.lower()
    source = ctx.get_parameter_source("style")
    style_explicit = source is not None and source.name == "COMMANDLINE"
    if job_arg is not None:
        if verb != "status":
            raise typer.Exit(refuse("JOB applies to status only"))
        if job is not None and job != job_arg:
            raise typer.Exit(refuse("JOB and --job name different jobs"))
        job = job_arg
    if style_explicit and verb != "status":
        raise typer.Exit(refuse("--style applies to status only"))
    if json_output and style_explicit:
        raise typer.Exit(refuse("--json and --style cannot be combined"))
    if brief and style_explicit and style is OutputStyle.focused:
        raise typer.Exit(refuse("--brief and --style focused cannot be combined"))
    if brief and style is OutputStyle.focused:
        style = OutputStyle.neutral
    known, predicates = _QUERY_VERBS, _QUERY_PREDICATES
    if verb not in known and verb not in predicates:
        raise typer.Exit(refuse(f"unknown query {what!r} ({'|'.join([*known, *predicates])})"))
    if json_output and verb != "status":
        raise typer.Exit(refuse("--json applies to status only"))
    _check_paging(
        verb, since is not None, bool(name), transition, limit, cursor is not None, forward
    )
    if json_output and brief:
        raise typer.Exit(refuse("--json and --brief cannot be combined"))
    if verb in predicates:
        if job is None:
            raise typer.Exit(refuse(f"{verb} requires --job"))
        response = _control_roundtrip(socket_path, {"cmd": "status", "job": job})
        if not response.get("ok"):
            raise typer.Exit(refuse(str(response.get("error", "status query failed"))))
        current = response["jobs"][job]["status"]
        typer.echo(current)
        raise typer.Exit(0 if current in predicates[verb] else 1)
    if brief and verb != "status":
        raise typer.Exit(refuse("--brief applies to status only"))
    if verb in ("global", "globals") and not name:
        raise typer.Exit(refuse(f"{verb} requires --name (repeat it for several)"))
    if verb == "global" and len(name or ()) > 1:
        raise typer.Exit(refuse("global names one; use `globals` for several"))
    request: dict[str, Any] = {"cmd": verb}
    if job is not None:
        request["job"] = job
    if verb == "transitions":
        request |= _transitions_request(transition, limit, cursor, forward)
    if verb == "history":
        request |= _history_request(job, limit, cursor)
    if since is not None:
        request["since"] = since
    if name:
        # one verb per shape, as the server has them: `global` names one and `globals` a list,
        # so a client wanting a single revision need not unwrap a map
        request.update({"name": name[0]} if verb == "global" else {"names": list(name)})
    if verb != "subscribe":
        response = _control_roundtrip(socket_path, request)
        if verb == "status" and not json_output:
            if not response.get("ok"):
                raise typer.Exit(refuse(str(response.get("error", "status query failed"))))
            for line in status_lines(
                response, style, full=job is not None and not brief, only_row=job if brief else None
            ):
                typer.echo(line)
            raise typer.Exit(0)
        _answer_or_exit(response)
    _stream_subscribe(socket_path, request)
