"""Injected kernel boot identity: wrapper-protocol §3 and restart under DL-433.

Only the procfs read is redirected. No production setting or reboot is involved. A restart reads
no boot identity: its start-up function ends what carries the run root's marker, and nothing
from an earlier boot can carry it (DL-580).
"""

from __future__ import annotations

import asyncio
import builtins
import errno
import subprocess
from pathlib import Path
from typing import Any

import pytest
from store_surgery import rows
from test_restart import T0, _close, _jil, _restart, _write

from dsl41 import runner_procid, runner_stops
from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner_adapters import FakeAdapter
from dsl41.runner_clock import VirtualClock
from dsl41.runner_startup import start_run


@pytest.fixture
def boot_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect only the kernel boot-ID file; process stat and cookie reads stay real."""
    path = tmp_path / "boot_id"
    path.write_text("boot-a\n", encoding="ascii")

    def kernel_open(name: Any, *args: Any, **kwargs: Any) -> Any:
        if name == "/proc/sys/kernel/random/boot_id":
            name = path
        return builtins.open(name, *args, **kwargs)

    monkeypatch.setattr(runner_procid, "open", kernel_open, raising=False)
    return path


def test_changed_boot_keeps_holds_and_run_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boot_file: Path
) -> None:
    """DL-433: gone attempts rerun or hold; durable holds and invocation survive."""
    run_root = tmp_path / "run"
    text = _jil("rerun", "marked", "held")
    roots: list[str] = []

    async def first() -> None:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
            non_idempotent={"marked": "synthetic non-idempotent effect"},
        )
        try:
            roots.append(engine.root_id)
            for job, kind in (
                ("held", "ON_HOLD"),
                ("rerun", "STARTJOB"),
                ("marked", "STARTJOB"),
            ):
                engine.inject(Event(at=T0, kind=kind, payload={"job": job}))
            await engine.run_until_quiescent(T0)
        finally:
            await _close(engine)

    asyncio.run(first())
    dispatches = [b for _, k, b in rows(run_root) if k == "dispatch"]
    assert [b["job"] for b in dispatches] == ["rerun", "marked"]
    for pid, dispatch in enumerate(dispatches, 1_000_000_000):
        _write(
            dispatch,
            "spawn.json",
            command_pid=pid,
            command_pgid=pid,
            command_start_time="ticks:7",
            boot_id=runner_procid.current_boot_id(),
        )
    boot_file.write_text("boot-b\n", encoding="ascii")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("an earlier boot's records must not cause a signal")

    monkeypatch.setattr(runner_procid, "linux_group_pids", forbidden)
    monkeypatch.setattr(runner_stops, "_signal_each", forbidden)
    monkeypatch.setattr(runner_procid, "killpg_quiet", forbidden)
    engine = _restart(run_root, text)
    assert engine.root_id == roots[0]
    assert engine.oracle.store.job["held"].on_hold
    assert engine.oracle.store.job["marked"].on_hold
    assert engine.oracle.store.job["marked"].status == "FAILURE"
    assert engine.evidence["marked"]["cause"] == "engine_death"
    outcomes = [b for _, k, b in rows(run_root) if k == "outcome"]
    assert [(b["job"], b["outcome"], b["cause"]) for b in outcomes] == [
        ("rerun", "unobservable", "engine_death"),
        ("marked", "unobservable", "engine_death"),
    ]
    assert all("ladder" not in b for b in outcomes)
    plans = [b for _, k, b in rows(run_root) if k == "follow_up" and b["event"] == "plan"]
    assert [(b["job"], b["plan"]) for b in plans] == [("rerun", "rerun"), ("marked", "hold")]
    [replacement] = [b for _, k, b in rows(run_root) if k == "dispatch" and b["ordinal"] == 2]
    original = dispatches[0]
    assert (replacement["job"], replacement["run_number"], replacement["after"]) == (
        "rerun",
        1,
        "engine_death",
    )
    assert replacement["attempt"] != original["attempt"]
    for name in ("DSL41_JOB", "DSL41_RUN_NUMBER", "DSL41_SCHEDULED_AT"):
        assert replacement["env"][name] == original["env"][name]


@pytest.mark.parametrize("error", [errno.ENOENT, errno.EACCES])
@pytest.mark.parametrize("fallback", ["sysctl", "unknown", "missing-sysctl"])
def test_unreadable_boot_id_keeps_the_existing_fallback(
    monkeypatch: pytest.MonkeyPatch, error: int, fallback: str
) -> None:
    """Read errors try sysctl; no usable reply gives unknown; exec failure propagates."""

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(error, "synthetic boot-ID read error")

    def sysctl(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv == ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
        if fallback == "missing-sysctl":
            raise FileNotFoundError(errno.ENOENT, "synthetic missing sysctl")
        return subprocess.CompletedProcess(argv, 0 if fallback == "sysctl" else 1, " boot-b\n")

    monkeypatch.setattr(runner_procid, "open", unreadable, raising=False)
    monkeypatch.setattr(runner_procid.subprocess, "run", sysctl)
    if fallback == "missing-sysctl":
        with pytest.raises(FileNotFoundError, match="synthetic missing sysctl"):
            runner_procid.current_boot_id()
    else:
        assert runner_procid.current_boot_id() == ("boot-b" if fallback == "sysctl" else "unknown")
