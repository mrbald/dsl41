"""`time_watchdog` and the reads it wraps on the engine's loop (DL-572)."""

from __future__ import annotations

import asyncio
import os
import socket as socket_mod
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dsl41 import runner_adapters, time_watchdog as watchdog
from dsl41.oracle_state import Event
from dsl41.ir import lower_source
from dsl41.runner import Engine
from dsl41.runner_access import peer_principal
from dsl41.runner_adapters import FileWatcherAdapter, observe_pattern
from dsl41.runner_clock import VirtualClock
from dsl41.time_watchdog import time_watchdog

T0 = datetime(2026, 7, 1, 8, 0)


def _lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if "slow:" in line]


class _Clock:
    """A clock that answers the given readings in order."""

    def __init__(self, *readings: float) -> None:
        self.readings = list(readings)

    def __call__(self) -> float:
        return self.readings.pop(0)


def test_a_block_under_the_threshold_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(100.0, 102.0))
    with time_watchdog("reading /quick", 3):
        pass
    assert capsys.readouterr().err == ""


def test_a_block_at_the_threshold_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 3.0))
    with time_watchdog("reading /edge", 3):
        pass
    assert capsys.readouterr().err == ""


def test_a_block_over_the_threshold_writes_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(100.0, 107.2))
    with time_watchdog("reading /mnt/slow/file", 3):
        pass
    assert (
        capsys.readouterr().err
        == "dsl41: WARNING: slow: reading /mnt/slow/file took 7.2 s (over 3 s)\n"
    )


def test_the_default_threshold_is_three_seconds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert watchdog.SLOW_READ_S == 3.0
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 3.5, 10.0, 12.9))
    with time_watchdog("reading /over"):
        pass
    with time_watchdog("reading /under"):
        pass
    assert _lines(capsys) == ["dsl41: WARNING: slow: reading /over took 3.5 s (over 3 s)"]


def test_a_block_that_raises_still_writes_and_the_exception_propagates(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 9.0))
    failure = OSError(5, "I/O error")
    with pytest.raises(OSError) as caught:
        with time_watchdog("reading /dead", 3):
            raise failure
    assert caught.value is failure
    assert _lines(capsys) == ["dsl41: WARNING: slow: reading /dead took 9.0 s (over 3 s)"]


def test_the_decorator_form_times_each_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 5.0, 10.0, 11.0))

    @time_watchdog("reading /decorated", 3)
    def read(value: int) -> int:
        return value + 1

    assert read(1) == 2
    assert read(2) == 3
    assert _lines(capsys) == ["dsl41: WARNING: slow: reading /decorated took 5.0 s (over 3 s)"]


def test_a_label_with_a_line_break_stays_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 9.0))
    label = "reading /a\nb\r" + chr(0x2028) + "c" + chr(0x85) + "d\udcff"
    with time_watchdog(label, 3):
        pass
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert err == (
        "dsl41: WARNING: slow: reading /a\\nb\\r\\u2028c\\u0085d\\udcff took 9.0 s (over 3 s)\n"
    )


def test_a_report_that_cannot_be_written_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        def write(self, _text: str) -> int:
            raise ValueError("closed")

        def flush(self) -> None:
            raise ValueError("closed")

    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 9.0))
    monkeypatch.setattr("sys.stderr", Broken())
    with time_watchdog("reading /closed", 3):
        pass


def test_no_error_stream_drops_the_line_and_writes_nothing_to_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(watchdog, "_clock", _Clock(0.0, 9.0))
    monkeypatch.setattr("sys.stderr", None)
    with time_watchdog("reading /nowhere", 3):
        pass
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------- the call sites


def test_a_slow_watch_pattern_names_the_pattern(
    tmp_path: Path, slow_reads, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.csv").write_text("x")
    assert [Path(o.path).name for o in observe_pattern(str(tmp_path / "*.csv"), 0)] == ["a.csv"]
    assert _lines(capsys) == [
        f"dsl41: WARNING: slow: reading the watch pattern {tmp_path}/*.csv took 10.0 s (over 3 s)"
    ]


def test_a_slow_exact_watch_file_names_the_path(
    tmp_path: Path, slow_reads, capsys: pytest.CaptureFixture[str]
) -> None:
    watch_file = tmp_path / "watched.txt"
    watch_file.write_bytes(b"abcdef")
    text = (
        f"insert_job: fwj\njob_type: f\nwatch_file: {watch_file}\n"
        "watch_interval: 60\nwatch_file_min_size: 5\n"
    )

    async def scenario() -> None:
        engine = Engine(
            lower_source(text), clock=VirtualClock(start=T0), adapters={"FW": FileWatcherAdapter()}
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "fwj"}))
        await engine.run_until_quiescent(T0 + timedelta(seconds=90))
        await engine.shutdown()

    asyncio.run(scenario())
    assert f"dsl41: WARNING: slow: reading {watch_file} took 10.0 s (over 3 s)" in _lines(capsys)


def test_a_slow_output_open_names_the_job_and_the_path(
    tmp_path: Path, slow_reads, capsys: pytest.CaptureFixture[str]
) -> None:
    out, err = tmp_path / "job.out", tmp_path / "job.err"
    job = lower_source(
        f"insert_job: outjob\njob_type: c\ncommand: true\nstd_out_file: {out}\n"
        f"std_err_file: {err}\n"
    ).jobs["outjob"]
    spec = {"stdout_path": str(out), "stderr_path": str(err)}
    runner_adapters._prepare_output_files(job, spec, "truncate")
    assert _lines(capsys) == [
        f"dsl41: WARNING: slow: opening outjob std_out_file {out} took 10.0 s (over 3 s)",
        f"dsl41: WARNING: slow: opening outjob std_err_file {err} took 10.0 s (over 3 s)",
    ]
    assert out.exists() and err.exists()


def test_a_slow_group_lookup_names_the_uid(slow_reads, capsys: pytest.CaptureFixture[str]) -> None:
    left, right = socket_mod.socketpair(socket_mod.AF_UNIX)
    try:
        assert peer_principal(left) is not None
    finally:
        left.close()
        right.close()
    assert _lines(capsys) == [
        f"dsl41: WARNING: slow: looking up the groups of uid {os.getuid()} took 10.0 s (over 3 s)"
    ]
