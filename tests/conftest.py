"""Fixtures shared across the test suite."""

from __future__ import annotations

import contextlib
import os
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

# records state-machine transition hits for scripts/transition_coverage.py
pytest_plugins = ["transition_hits_plugin", "leak_detector_plugin"]

# A pytest-xdist worker shares the box with three others, so an example can
# stall past hypothesis's 200 ms deadline and fail as Flaky when its replay does
# not stall. The deadline is a speed check, not a correctness one; under a
# worker it is off, and every other setting is unchanged. xdist sets the
# variable before the worker loads this file.
if os.environ.get("PYTEST_XDIST_WORKER"):
    from hypothesis import settings

    settings.register_profile("xdist-worker", deadline=None)
    settings.load_profile("xdist-worker")


@pytest.fixture(autouse=True)
def _restore_recursion_limit():
    """The oracle the engine and every replay build raises the interpreter's
    recursion limit (`oracle.RECURSION_LIMIT`), for the whole process.
    Each test gets back the limit it started with, so a test that relies on
    the default limit does not depend on which tests ran before it. Only the
    oracle's raise is put back: a test that sets the limit itself restores it,
    or the leak detector names it (DL-355)."""
    from dsl41.oracle import RECURSION_LIMIT

    limit = sys.getrecursionlimit()
    yield
    if sys.getrecursionlimit() == max(limit, RECURSION_LIMIT):
        sys.setrecursionlimit(limit)


@pytest.fixture(autouse=True)
def clear_ambient_dsl41_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI tests select their own engine, including when run inside a job (DL-459)."""
    monkeypatch.delenv("DSL41_SOCKET", raising=False)


@pytest.fixture
def local_timezone() -> Iterator[Callable[[str], None]]:
    """Isolate host-local rendering in a DST zone and restore libc and TZ (DL-355)."""
    previous = os.environ.get("TZ")

    def select(zone: str) -> None:
        os.environ["TZ"] = zone
        time.tzset()

    try:
        select("Europe/Zurich")
        yield select
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.fixture
def fixed_zone_names() -> Iterator[dict[str, bytes | None]]:
    """DL-62/DL-477: city matches use fixed names and data identities."""
    from dsl41 import timezones

    zones = {
        "UTC",
        "Europe/Zurich",
        "Europe/London",
        "America/New_York",
        "America/Indianapolis",
        "America/Indiana/Indianapolis",
        "A/X",
        "B/X",
    }
    data: dict[str, bytes | None] = {zone: zone.encode() for zone in zones}
    data["America/Indianapolis"] = data["America/Indiana/Indianapolis"]
    timezones._zone_tables.cache_clear()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(timezones, "available_timezones", lambda: set(data))
            patch.setattr(timezones, "_zone_bytes", data.get)
            yield data
    finally:
        timezones._zone_tables.cache_clear()


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain terminal for a CLI test: no colour and 200 columns. The help text
    and error panels of typer and rich then read the same under a terminal and in
    CI. TERM stays as it is: rich answers 80 columns to a dumb terminal whatever
    COLUMNS says. A test that asserts colour or a given width sets its own."""
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)


def _subreaper_prctl():
    """Linux's libc `prctl`, or None elsewhere."""
    if not sys.platform.startswith("linux"):
        return None
    import ctypes

    try:
        return ctypes.CDLL("libc.so.6", use_errno=True).prctl
    except (OSError, AttributeError):
        return None


_PRCTL = _subreaper_prctl()


@pytest.fixture(autouse=True)
def _restore_child_subreaper():
    """An in-process `Supervisor.run()` and the subreaper test make this
    pytest process a child subreaper (Linux), and the flag outlives the test.
    Left set, a command that a later test orphans by killing its wrapper
    reparents to this process, which never reaps it: it stays a zombie,
    `kill(pid, 0)` keeps succeeding, and a poll for its death times out. Under
    pytest-xdist a worker that ran test_runner_supervisor.py before
    test_runner_lifecycle.py failed two tests that way. Each test gets back
    the flag it started with."""
    if _PRCTL is None:
        yield
        return
    import ctypes

    flag = ctypes.c_int(0)
    read = _PRCTL(37, ctypes.byref(flag), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    yield
    if read:
        _PRCTL(36, flag.value, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER


_RUN_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _note_run_ends() -> list[int]:
    """Count each end of `dsl41 run` in this process: `cli_run._ignore_stop_signals` is
    wrapped once, at import, so a test's own `monkeypatch.undo()` cannot remove the count."""
    from dsl41 import cli_run

    ends = [0]
    ignore = cli_run._ignore_stop_signals

    def ignore_and_count() -> None:
        ends[0] += 1
        ignore()

    cli_run._ignore_stop_signals = ignore_and_count
    return ends


_RUN_ENDS = _note_run_ends()


@pytest.fixture(autouse=True)
def _restore_run_signal_handlers():
    """The end of `dsl41 run` sets SIGINT, SIGTERM and SIGHUP to `SIG_IGN` and does not put
    back the handlers it found (DL-581). Tests run it in-process, and under coverage the
    handler it found is coverage's SIGTERM handler, which saves the worker's data. A test in
    which the run's end ran gets back the handlers it started with, where the handler now is
    the ignore. Any other change, and any change in a test where the run's end did not run,
    is the leak detector's to name (DL-355); the detector then puts it back too."""
    ends = _RUN_ENDS[0]
    handlers = [signal.getsignal(sig) for sig in _RUN_SIGNALS]
    yield
    for sig, handler in zip(_RUN_SIGNALS, handlers, strict=True):
        now = signal.getsignal(sig)
        ended = _RUN_ENDS[0] != ends
        if ended and handler is not None and now is not handler and now is signal.SIG_IGN:
            signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def _restore_match_bound_handler():
    """The first bounded pass installs the `SIGVTALRM` handler of
    `match_bound` for the life of the process (DL-514). A test that leaves a
    pass armed fails here, before the restore, since a later delivery would
    meet the old handler. Each test gets back the handler it started with,
    where the handler now is that one. Any other change is the leak
    detector's to name (DL-355)."""
    from dsl41 import match_bound

    handler = signal.getsignal(signal.SIGVTALRM)
    yield
    assert match_bound._deadline is None, "a bounded pass was left armed"
    assert signal.getitimer(signal.ITIMER_VIRTUAL) == (0.0, 0.0), "the pass timer was left armed"
    now = signal.getsignal(signal.SIGVTALRM)
    if now is match_bound._on_vtalrm and handler is not now:
        signal.signal(signal.SIGVTALRM, handler)


@pytest.fixture
def own_recursion_limit():
    """For a test that sets the interpreter's recursion limit itself: it gets
    back the limit it started with."""
    limit = sys.getrecursionlimit()
    yield
    sys.setrecursionlimit(limit)


@pytest.fixture
def oracle_recursion_limit():
    """The oracle's limit from the start of the test: hypothesis warns when a
    test changes the limit while it runs, as building that oracle does."""
    from dsl41.oracle import RECURSION_LIMIT

    sys.setrecursionlimit(max(sys.getrecursionlimit(), RECURSION_LIMIT))


@pytest.fixture
def short_root():
    """A short-path base directory for AF_UNIX sockets. pytest's `tmp_path`
    lives deep under the platform temp dir and can exceed `sun_path`'s
    length limit (104 bytes on macOS) once a socket file is appended --
    unlike ordinary files, unix-socket paths have no workaround for that, so
    tests that bind one use this instead of `tmp_path`."""
    directory = tempfile.mkdtemp(prefix="dsl41-", dir="/tmp")
    try:
        yield Path(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def alive_as(pid: int, token: str) -> bool:
    """A test's check that `pid` is still the process whose start token is `token`, and no
    zombie: one look at it (`runner_procid._proc_look`)."""
    from dsl41.runner_procid import _proc_look, start_tokens_match

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # another uid's process: the token decides
    look = _proc_look(pid)
    return look is not None and start_tokens_match(look[0], token) and not look[1]


def cleanup_owned_processes(
    root: Path, grace: float = 1.0, *, evidence: list[str] | None = None
) -> list[str]:
    """Stop verified test-owned processes; report survivors and rejected live candidates."""
    from dsl41.runner_procid import proc_is_zombie, proc_start_token

    evidence = [] if evidence is None else evidence
    reports = []
    rejected: set[int] = set()
    owned: dict[tuple[int, str], Path] = {}
    for path in root.rglob("spawn.json"):
        raw = path.read_text()
        evidence.append(f"ownership={path} contents={raw!r}")
        record = json.loads(raw)
        for pid_key, token_key in (
            ("wrapper_pid", "wrapper_start_time"),
            ("command_pid", "command_start_time"),
        ):
            pid, token = record.get(pid_key), record.get(token_key)
            if isinstance(pid, int) and isinstance(token, str):
                owned[pid, token] = path
    for path in (*root.rglob("*.ready"), *root.rglob("ready")):
        raw = path.read_text()
        try:
            pid = int(raw)
        except ValueError:
            reports.append(f"invalid readiness ownership={path} contents={raw!r}")
            continue
        scripts = [str(script) for script in path.parent.glob("*.py")]
        command = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        token = proc_start_token(pid)
        verified = token is not None and alive_as(pid, token)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        else:
            alive = not proc_is_zombie(pid)
        detail = (
            f"pid={pid} ownership={path} contents={raw!r} scripts={scripts!r} "
            f"ps={command.args!r} status={command.returncode} stdout={command.stdout!r} "
            f"stderr={command.stderr!r} token={token!r} verified={verified} alive={alive}"
        )
        evidence.append(detail)
        matches = command.returncode == 0 and any(script in command.stdout for script in scripts)
        if alive and (not matches or not verified):
            reports.append(f"unverified {detail}")
            rejected.add(pid)
        elif matches and verified:
            owned.setdefault((pid, token), path)
    survivors = {
        identity: path
        for identity, path in owned.items()
        if identity[0] not in rejected and alive_as(*identity)
    }
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, token in survivors:
            if alive_as(pid, token):
                with contextlib.suppress(OSError):
                    os.kill(pid, sig)
        deadline = time.monotonic() + grace
        while any(alive_as(*identity) for identity in survivors):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    return reports + [
        f"pid={pid} token={token!r} ownership={path} alive={alive_as(pid, token)}"
        for (pid, token), path in survivors.items()
    ]


@pytest.fixture
def owned_processes(request: pytest.FixtureRequest):
    """Check ownership files before pytest deletes this test's root, including on call failure."""
    root = request.getfixturevalue(
        "short_root" if "short_root" in request.fixturenames else "tmp_path"
    )
    yield
    evidence: list[str] = []
    survivors = cleanup_owned_processes(root, evidence=evidence)
    if survivors:
        pytest.fail(
            "test-owned process cleanup:\n" + "\n".join(survivors + evidence), pytrace=False
        )


def _configuration(state, phase):
    """`phase` and its ancestors in a statechart's tree, or None when absent."""
    if state.name == phase:
        return frozenset({phase})
    for region in state.regions:
        for child in region.states:
            below = _configuration(child, phase)
            if below is not None:
                return below | {state.name}
    return None


@pytest.fixture
def slow_reads(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Make every `time_watchdog` block read as taking `seconds` (DL-572), with no sleeping:
    the module's clock steps by that much at each reading. Call the returned function to
    choose the step; the default step is 10 s."""
    import itertools

    from dsl41 import time_watchdog

    def set_step(seconds: float = 10.0) -> None:
        ticks = itertools.count(step=seconds)
        monkeypatch.setattr(time_watchdog, "_clock", lambda: float(next(ticks)))

    set_step()
    return set_step
