"""One reader for the wrapper's spool records (DL-582, docs/wrapper-protocol.md ss3).

Every reader of `spawn.json` and `status.json` goes through one decoder, which reads each file
once and answers one of three: absent (no file), readable (a record of this attempt in a
version this build reads) or refused (a file is there and it is not that). A time field that
fails its check is dropped: the outcome that reads stands, so exit 0 with a damaged `ended_at`
is a success whose end is the journal's time. The outer outcome, a `terminated` record's cause,
the identity and the version are not dropped: a damaged one refuses the record. Refused is
never absent: while the engine runs it is read as no record, the lost wrapper's path; at a
restart it quarantines the attempt.

The restart cases write the spool of an attempt the engine left open; the live cases freeze
the real wrapper after it wrote `status.json` and before it exits, edit the file, and let the
wrapper go on, so the adapter reads the edited file. The offline history reads the same files.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from contextlib import closing

from store_surgery import rows

from dsl41.ir import lower_source
from dsl41.oracle_state import Event
from dsl41.runner import Engine
from dsl41.runner_adapters import (
    FakeAdapter,
    LocalCommandAdapter,
    SpoolRecord,
    decode_spool_record,
    read_spool_record,
)
from dsl41.runner_clock import RealClock, VirtualClock
from dsl41.runner_config import EngineSettings
from dsl41.runner_history import read_run_root, read_spool
from dsl41.runner_journal import STORE_NAME
from dsl41.runner_runs import Request, Restored, answer
from dsl41.runner_store import SqliteStore
from dsl41.runner_startup import resume_run, start_run
from dsl41.runner_wrapper import PAUSE_ENV

T0 = datetime(2026, 7, 1, 8, 0)
GRACE = EngineSettings(grace_term_s=0.2, grace_kill_s=0.3)
RUN = "5b0c3f0e-6a52-4d3e-9a0b-2f7d6c1e4a10"
OTHER = "00000000-0000-4000-8000-00000000beef"
IDENTITY: dict[str, Any] = {"run_id": RUN, "job": "j", "run_number": 1}
TEXT = "insert_job: j\njob_type: c\ncommand: true\n"
TIMEOUT_S = 30.0
STARTED = "2026-07-01T08:00:01.250000+00:00"
ENDED = "2026-07-01T08:00:09.500000+00:00"


#: the process identity of a sound `spawn.json`
PIDS: dict[str, Any] = {
    "wrapper_pid": 4242,
    "command_pid": 4243,
    "command_pgid": 4243,
    # the rest of the keys the wrapper always writes: a token may be null, the boot id unknown
    "wrapper_start_time": "ticks:17",
    "command_start_time": None,
    "boot_id": "unknown",
}
#: the defined fields of a sound record of each file
SOUND: dict[str, dict[str, Any]] = {
    "spawn.json": PIDS,
    "status.json": {"outcome": "exited", "exit_code": 0},
}


def _decode(name: Any, body: object) -> SpoolRecord:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return decode_spool_record(name, data, **IDENTITY)


# ------------------------------------------------------------------ the decoder


@pytest.mark.parametrize(
    ("body", "why"),
    [
        pytest.param(b"{not json", "is not JSON text in UTF-8", id="malformed"),
        pytest.param(b"\xff\xfe{}", "is not JSON text in UTF-8", id="not-utf8"),
        pytest.param(b"[" * 100_000, "is not JSON text in UTF-8", id="nested-too-deep"),
        pytest.param(b'{"n": ' + b"9" * 5000 + b"}", "is not JSON text", id="int-too-long"),
        pytest.param([IDENTITY], "is not a JSON object", id="not-an-object"),
        pytest.param({**IDENTITY, "version": 2}, "has version 2;", id="version-2"),
        pytest.param({**IDENTITY, "version": True}, "has version True;", id="version-true"),
        pytest.param({**IDENTITY, "run_id": OTHER}, f"reports run_id {OTHER!r}", id="run-id"),
        pytest.param({**IDENTITY, "run_id": None}, "reports run_id None", id="no-run-id"),
        pytest.param({**IDENTITY, "job": "k"}, "names job 'k' run 1", id="job"),
        pytest.param({**IDENTITY, "run_number": 2}, "names job 'j' run 2", id="run-number"),
        pytest.param({**IDENTITY, "run_number": True}, "names job 'j' run True", id="run-true"),
        pytest.param({**IDENTITY, "run_number": 1.0}, "names job 'j' run 1.0", id="run-float"),
    ],
)
def test_a_record_that_is_not_this_attempt_s_is_refused(body: object, why: str) -> None:
    """Both files: a record that does not decode, of another version or of another attempt is
    refused, never absent, and gives no record. The run number is a wire integer (DL-582)."""
    for name in ("spawn.json", "status.json"):
        read = _decode(name, {**SOUND[name], **body} if isinstance(body, dict) else body)
        assert read.record is None and read.refused is not None, read
        assert read.refused.startswith(f"{name} ") and why in read.refused, read.refused


@pytest.mark.parametrize(
    ("status", "why"),
    [
        pytest.param({}, "has outcome None,", id="no-outcome"),
        pytest.param({"outcome": "gremlins"}, "has outcome 'gremlins',", id="unknown-outcome"),
        pytest.param({"outcome": ["exited"]}, "has outcome ['exited'],", id="list-outcome"),
        pytest.param({"outcome": "exited"}, "has exit_code None", id="no-exit-code"),
        pytest.param({"outcome": "exited", "exit_code": "7"}, "exit_code '7'", id="string-code"),
        pytest.param({"outcome": "exited", "exit_code": -1}, "exit_code -1", id="negative-code"),
        pytest.param({"outcome": "exited", "exit_code": 300}, "exit_code 300", id="code-300"),
        pytest.param({"outcome": "exited", "exit_code": True}, "exit_code True", id="code-true"),
        pytest.param({"outcome": "signaled", "signal": 0}, "has signal 0", id="signal-0"),
        pytest.param({"outcome": "signaled"}, "has signal None", id="no-signal"),
        pytest.param(
            {"outcome": "terminated", "cause": "parent lo$t", "observed": None},
            "has cause 'parent lo$t' on a terminated record",
            id="damaged-cause",
        ),
        pytest.param(
            {"outcome": "terminated", "observed": None},
            "has cause None on a terminated record",
            id="no-cause",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": ["parent lost"], "observed": None},
            "has cause ['parent lost']",
            id="list-cause",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "spawn record write failed?", "observed": None},
            "has cause 'spawn record write failed?'",
            id="spawn-record-prefix",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "parent lost"},
            "has no observed end",
            id="no-observed",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "parent lost", "observed": "garbled"},
            "has observed 'garbled', not a command's end",
            id="garbled-observed",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "parent lost", "observed": 1.5},
            "has observed 1.5",
            id="scalar-observed",
        ),
        pytest.param(
            {"outcome": "spawn_failed"}, "has no error on a spawn_failed record", id="no-error"
        ),
        pytest.param(
            {
                "outcome": "terminated",
                "cause": "spawn record write failed (EIO); killed",
                "observed": None,
            },
            "has a null observed end with a cause the wrapper writes after the launch",
            id="spawn-record-null-observed",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "kill requested", "observed": {"outcome": "x"}},
            "has observed outcome 'x'",
            id="observed-outcome",
        ),
        pytest.param(
            {
                "outcome": "terminated",
                "cause": "parent lost",
                "observed": {"outcome": "exited", "exit_code": 256},
            },
            "has observed exit_code 256",
            id="observed-code",
        ),
    ],
)
def test_a_status_whose_outcome_fields_are_not_sound_is_refused(
    status: dict[str, Any], why: str
) -> None:
    """The fields an outcome defines are not incidental: an impossible exit code or signal,
    and a stop's cause or observed end the wrapper does not write, refuse the record, since
    dropping them would turn an interruption into a natural end or an impossible exit into a
    verdict (DL-582)."""
    read = _decode("status.json", {**IDENTITY, **status})
    assert read.record is None and read.refused is not None and why in read.refused, read


@pytest.mark.parametrize(
    "status",
    [
        {"outcome": "exited", "exit_code": 0},
        {"outcome": "exited", "exit_code": 255},
        {"outcome": "signaled", "signal": 9},
        {"outcome": "spawn_failed", "error": "EMFILE"},
        {"outcome": "spawn_failed", "error": {"errno": 24}},  # kept, the text it becomes
        {"outcome": "terminated", "cause": "parent lost", "observed": None},
        {
            "outcome": "terminated",
            "cause": "kill requested",
            "observed": {"outcome": "signaled", "signal": 15},
        },
        {
            "outcome": "terminated",
            "cause": "spawn record write failed ([Errno 28] No space left on device); killed",
            "observed": {"outcome": "exited", "exit_code": 0},
        },
    ],
)
def test_a_status_the_wrapper_writes_reads_as_written(status: dict[str, Any]) -> None:
    record = {"version": 1, **IDENTITY, **status, "ended_at": ENDED}
    assert _decode("status.json", record) == SpoolRecord("status.json", record)


@pytest.mark.parametrize(
    ("status", "defined"),
    [
        pytest.param(
            {"outcome": "exited", "exit_code": 7, "observed": {"x": 1.5}, "cause": [1]},
            {"outcome": "exited", "exit_code": 7},
            id="exited-with-observed",
        ),
        pytest.param(
            {"outcome": "signaled", "signal": 15, "exit_code": 0, "error": "x"},
            {"outcome": "signaled", "signal": 15},
            id="signaled-with-exit-code",
        ),
        pytest.param(
            {
                "outcome": "terminated",
                "cause": "parent lost",
                "observed": {"outcome": "exited", "exit_code": 0, "x": 1.5},
                "exit_code": 3,
            },
            {
                "outcome": "terminated",
                "cause": "parent lost",
                "observed": {"outcome": "exited", "exit_code": 0},
            },
            id="terminated-with-extras",
        ),
    ],
)
def test_a_readable_record_carries_only_the_fields_its_outcome_defines(
    status: dict[str, Any], defined: dict[str, Any]
) -> None:
    """DL-582: a field the outcome does not define is neither looked at nor carried on, so
    nothing else in the file reaches the translation, the journal or the history."""
    read = _decode("status.json", {"version": 1, **IDENTITY, **status, "ended_at": ENDED, "u": 1.5})
    assert read == SpoolRecord(
        "status.json", {"version": 1, **IDENTITY, **defined, "ended_at": ENDED}
    )


def test_the_spawn_record_cause_is_one_definition_the_wrapper_writes() -> None:
    """DL-582: the wrapper writes the spawn-record failure in the form the reader accepts; the
    OS error's text is opaque."""
    from dsl41 import runner_wrapper

    cause = runner_wrapper.SPAWN_RECORD_CAUSE.format(OSError(28, "No space left; (odd)\nx"))
    assert runner_wrapper.is_spawn_record_cause(cause)
    observed = {"outcome": "signaled", "signal": 15}
    status = {**IDENTITY, "outcome": "terminated", "cause": cause, "observed": observed}
    assert _decode("status.json", status).record == status
    assert not runner_wrapper.is_spawn_record_cause(cause + "!")
    assert not runner_wrapper.is_spawn_record_cause(None)


@pytest.mark.parametrize(
    ("spawn", "why"),
    [
        pytest.param({**PIDS, "command_pid": -1, "command_pgid": -1}, "command_pid -1", id="neg"),
        pytest.param({**PIDS, "wrapper_pid": "4242"}, "wrapper_pid '4242'", id="string-pid"),
        pytest.param({**PIDS, "command_pgid": True}, "command_pgid True", id="bool-pgid"),
        pytest.param({**PIDS, "wrapper_pid": None}, "wrapper_pid None", id="null-pid"),
        pytest.param({**PIDS, "command_pgid": 7}, "command_pgid that is not", id="own-group"),
    ],
)
def test_a_spawn_with_a_damaged_process_identity_is_refused(
    spawn: dict[str, Any], why: str
) -> None:
    read = _decode("spawn.json", {**IDENTITY, **spawn})
    assert read.record is None and read.refused is not None and why in read.refused, read


@pytest.mark.parametrize("key", list(PIDS))
def test_a_spawn_without_a_key_the_wrapper_always_writes_is_refused(key: str) -> None:
    """DL-582: `spawn.json` is readable only with every key the wrapper writes there."""
    spawn = {**IDENTITY, **{k: v for k, v in PIDS.items() if k != key}, "started_at": STARTED}
    read = _decode("spawn.json", spawn)
    assert read.record is None and read.refused is not None and key in read.refused, read


def test_a_spawn_s_tokens_are_strings_or_null_and_its_boot_id_a_string() -> None:
    """DL-582: a start token is opaque text or null, the boot id any text; a number or an
    array refuses the record. A field the identity does not define is not carried on."""
    spawn = {
        **IDENTITY,
        **PIDS,
        "wrapper_start_time": None,
        "command_start_time": "lstart:Sat Jul 11 14:19:32 2026",
        "boot_id": "unknown",
        "started_at": STARTED,
    }
    assert _decode("spawn.json", {**spawn, "x": 1.5}).record == spawn
    for key, bad in (("command_start_time", 17), ("wrapper_start_time", []), ("boot_id", [])):
        read = _decode("spawn.json", {**spawn, key: bad})
        assert read.record is None and read.refused == (
            f"spawn.json has {key} {bad!r}, not a string" + (" or null" if key != "boot_id" else "")
        )


def test_a_missing_time_is_dropped_as_a_damaged_one() -> None:
    """DL-582: the wrapper always writes its times, so a missing one is damage: listed in
    `dropped`, one log line."""
    for name, field in (("spawn.json", "started_at"), ("status.json", "ended_at")):
        rest = {**IDENTITY, **SOUND[name]}
        read = _decode(name, rest)
        assert read == SpoolRecord(name, rest, dropped=((field, None),))
        [line] = read.lines("j.1.1")
        assert line == f"dsl41: j.1.1: {name} {field} is missing: dropped (DL-582)"


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("yesterday", "'yesterday'"),
        (None, "None"),
        (17, "17"),
        ("2026-07-01", "'2026-07-01'"),  # a date alone
        ("2026-07-01T08:00:09", "'2026-07-01T08:00:09'"),  # a wall time with no zone
        ("0001-01-01T00:00:00+01:00", "'0001-01-01T00:00:00+01:00'"),  # no UTC instant
        ("x" * 200, "'" + "x" * 78 + "…"),
    ],
)
def test_a_time_field_that_fails_its_check_is_dropped_and_the_rest_reads(
    value: object, shown: str
) -> None:
    """Only the time fields are incidental: each is dropped with what the log shows, and the
    record reads (DL-582). Only an aware timestamp is a time."""
    for name, field in (("spawn.json", "started_at"), ("status.json", "ended_at")):
        rest = {**IDENTITY, **SOUND[name]}
        read = _decode(name, {**rest, field: value})
        assert read == SpoolRecord(name, rest, dropped=((field, shown),))
        assert read.dropped_fields == (field,)


def test_a_valid_instant_in_the_future_stands_as_evidence() -> None:
    status = {**IDENTITY, **SOUND["status.json"], "ended_at": "2999-01-01T00:00:00+05:30"}
    assert _decode("status.json", status).record == status


def test_the_log_says_what_a_dropped_end_became() -> None:
    """DL-582: the journal's time for a completion, unknown for an interruption, nothing for a
    late record; a dropped start, and a refusal."""
    status = _decode("status.json", {**IDENTITY, **SOUND["status.json"], "ended_at": "x"})
    head = "dsl41: j.1.1: status.json ended_at 'x' is not a timestamp: dropped"
    assert status.lines("j.1.1", "natural") == [
        f"{head}, so the attempt's end is the journal's time (DL-582)"
    ]
    assert status.lines("j.1.1", "spawn_failed") == status.lines("j.1.1", "natural")
    assert status.lines("j.1.1", "stopped") == [f"{head}, so the attempt's end is unknown (DL-582)"]
    assert status.lines("j.1.1") == [f"{head} (DL-582)"]
    [line] = _decode("spawn.json", {**IDENTITY, **PIDS, "started_at": 3}).lines("j.1.1")
    assert line == "dsl41: j.1.1: spawn.json started_at 3 is not a timestamp: dropped (DL-582)"
    spawn = _decode("spawn.json", {**IDENTITY, "version": 9})
    assert spawn.refusal("j.1.1").endswith(": the start time and pid are unknown (DL-582)")
    assert (
        _decode("status.json", b"[").refusal("j.1.1").endswith(": it is read as no record (DL-582)")
    )


def test_a_file_is_read_once_and_a_read_that_fails_refuses(tmp_path: Path) -> None:
    """No file is absent; an open or a read that fails refuses (a directory where the file
    should be reads EISDIR)."""
    assert read_spool_record(tmp_path, "status.json", **IDENTITY) == SpoolRecord("status.json")
    assert read_spool_record(tmp_path / "gone", "spawn.json", **IDENTITY) == SpoolRecord(
        "spawn.json"
    )
    (tmp_path / "status.json").mkdir()
    read = read_spool_record(tmp_path, "status.json", **IDENTITY)
    assert read.record is None and read.refused == "status.json unreadable: Is a directory"
    spawn = {**IDENTITY, **PIDS, "started_at": STARTED}
    (tmp_path / "spawn.json").write_text(json.dumps(spawn))
    if os.geteuid() != 0:  # root opens a file whatever its mode
        (tmp_path / "spawn.json").chmod(0)
        read = read_spool_record(tmp_path, "spawn.json", **IDENTITY)
        assert read.refused == "spawn.json unreadable: Permission denied"
        (tmp_path / "spawn.json").chmod(0o600)
    assert read_spool_record(tmp_path, "spawn.json", **IDENTITY).record == spawn


# ------------------------------------------------------------------ at a restart


def _left_open(run_root: Path, text: str = TEXT) -> dict[str, Any]:
    """A run root whose engine died with `j`'s attempt open (FakeAdapter parks it): its
    dispatch record."""

    async def first() -> None:
        engine = start_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0),
            adapters={"CMD": FakeAdapter(default=None)},
        )
        engine.inject(Event(at=T0, kind="STARTJOB", payload={"job": "j"}))
        await engine.run_until_quiescent(T0)
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()  # the engine dies: no shutdown record

    asyncio.run(first())
    [dispatch] = [b for _, k, b in rows(run_root) if k == "dispatch"]
    return dispatch


def _spool(dispatch: dict[str, Any], name: str, body: object) -> None:
    spool = Path(dispatch["spool"])
    spool.mkdir(parents=True, exist_ok=True)
    identity = {
        "version": 1,
        "run_id": dispatch["attempt"],
        "job": dispatch["job"],
        "run_number": dispatch["run_number"],
    }
    if isinstance(body, dict):
        body = json.dumps({**identity, **body})
    (spool / name).write_text(str(body))


def _restart(run_root: Path, text: str = TEXT) -> Engine:
    async def scenario() -> Engine:
        engine = await resume_run(
            lower_source(text),
            run_root,
            clock=VirtualClock(start=T0.replace(hour=9)),
            adapters={"CMD": FakeAdapter(default=None)},
            settings=GRACE,
        )
        await engine.run_until_quiescent(engine.clock.now())
        await engine.shutdown()
        assert engine.journal is not None
        engine.journal.close()
        return engine

    return asyncio.run(scenario())


def _outcomes(run_root: Path) -> list[dict[str, Any]]:
    return [b for _, k, b in rows(run_root) if k == "outcome"]


def _ordinals(run_root: Path) -> list[int]:
    return [b["ordinal"] for _, k, b in rows(run_root) if k == "dispatch"]


SPAWN = {"started_at": STARTED, **PIDS}


def _history_outcome(run_root: Path, ordinal: int = 1) -> dict[str, Any]:
    """The control `history` answer's outcome of `j` run 1's attempt `ordinal`."""
    with closing(SqliteStore(run_root / STORE_NAME, read_only=True)) as store:
        page = answer(
            store,
            Request("j", None, 20, None),
            upto=store.last_seq(),
            header={},
            restored=Restored(None, []),
        )
    [run] = page["runs"]
    [attempt] = [a for a in run["attempts"] if a["ordinal"] == ordinal]
    outcome: dict[str, Any] = attempt["outcome"]
    return outcome


def test_exit_0_with_a_damaged_end_is_a_success_at_a_restart(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """BUG-115: exit 0 with `ended_at: "yesterday"` is a success whose end is the journal's
    time, labelled so in the outcome record, in the recovered feed and in the `history`
    answer; no rerun, no crash, at this start or the next. The offline history shows the run
    on the journal's clock."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": "yesterday"})
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["status"]["dropped"]) == ("natural", ["ended_at"])
    assert "ended_at" not in outcome["status"] and outcome["status"]["started_at"] == STARTED
    [feed] = [b for _, k, b in rows(run_root) if k == "input" and b.get("source") == "reconcile"]
    # the journal's time stands in, and the input names where it came from
    assert feed["payload"]["ended_at"] == outcome["at"]
    assert feed["payload"]["dropped"] == ["ended_at"]
    assert engine.oracle.store.job["j"].status == "SUCCESS" and _ordinals(run_root) == [1]
    err = capfd.readouterr().err
    assert (
        "dsl41: j.1.1: status.json ended_at 'yesterday' is not a timestamp: dropped, so the"
        " attempt's end is the journal's time (DL-582)"
    ) in err
    _restart(run_root)  # the store reads back
    [row] = read_run_root(run_root)
    assert (row.status, row.exit_code, row.clock_source) == ("SUCCESS", 0, "journal")
    shown = _history_outcome(run_root)
    assert (shown["ended_at"], shown["dropped"]) == (outcome["at"], ["ended_at"])


def test_an_interruption_with_a_damaged_end_has_an_unknown_end_at_a_restart(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """A stop's record with `ended_at: "yesterday"`: the end is unknown, not the journal's
    time, and the frontier rule stands; the idempotent job runs again (DL-424, DL-582)."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    observed = {"outcome": "signaled", "signal": 15}
    _spool(
        dispatch,
        "status.json",
        {"outcome": "terminated", "cause": "parent lost", "observed": observed, "ended_at": "x"},
    )
    _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["cause"]) == ("stopped", "lifeline")
    assert outcome["status"]["dropped"] == ["ended_at"] and _ordinals(run_root) == [1, 2]
    assert not [b for _, k, b in rows(run_root) if k == "input" and b.get("source") == "reconcile"]
    assert (
        "dsl41: j.1.1: status.json ended_at 'x' is not a timestamp: dropped, so the attempt's"
        " end is unknown (DL-582)"
    ) in capfd.readouterr().err
    shown = _history_outcome(run_root)
    assert (shown["ended_at"], shown["dropped"]) == (None, ["ended_at"])


def test_a_genuine_exit_0_under_fail_codes_0_feeds_failure_with_the_raw_code(
    tmp_path: Path,
) -> None:
    """SEM-09 decides an exit the decoder reads: exit 0 under `fail_codes: 0` is a FAILURE,
    fed as the raw code 0."""
    text = TEXT + "fail_codes: 0\n"
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root, text)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": ENDED})
    engine = _restart(run_root, text)
    [feed] = [b for _, k, b in rows(run_root) if k == "input" and b.get("source") == "reconcile"]
    assert feed["payload"]["exit_code"] == 0 and "dropped" not in feed["payload"]
    assert engine.oracle.store.job["j"].status == "FAILURE" and _ordinals(run_root) == [1]


@pytest.mark.parametrize(
    ("status", "verdict", "evidence", "shown_code"),
    [
        pytest.param(
            {"outcome": "exited", "exit_code": 7, "observed": {"x": 1.5}},
            "FAILURE",
            {"exit_code": 7, "wrapper_outcome": "exited"},
            7,
            id="exited-7-with-observed",
        ),
        pytest.param(
            {"outcome": "signaled", "signal": 15, "exit_code": 0},
            "TERMINATED",
            {"signal": 15, "wrapper_outcome": "signaled"},
            None,
            id="signaled-15-with-exit-code",
        ),
    ],
)
def test_a_field_the_outcome_does_not_define_never_reaches_the_journal(
    tmp_path: Path,
    status: dict[str, Any],
    verdict: str,
    evidence: dict[str, Any],
    shown_code: int | None,
) -> None:
    """DL-582, BUG-115's class: a stray `observed` beside an exit, or an exit code beside a
    signal, is not carried on. The append succeeds, the outcome is the exit 7 or the signal
    15, and the history claims no other exit code; the next start reads the store back."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", {**status, "ended_at": ENDED})
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["outcome"] == "natural"
    assert {k: v for k, v in outcome["status"].items() if k in evidence} == evidence
    assert not {"observed", "error", "cause"} & outcome["status"].keys()
    assert set(outcome["status"]) & {"exit_code", "signal"} == set(evidence) - {"wrapper_outcome"}
    assert engine.oracle.store.job["j"].status == verdict and _ordinals(run_root) == [1]
    assert _history_outcome(run_root)["exit_code"] == shown_code
    _restart(run_root)  # the store reads back
    [row] = read_run_root(run_root)
    assert (row.status, row.exit_code) == (verdict, shown_code)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param({"command_start_time": 17}, id="numeric-token"),
        pytest.param({"boot_id": []}, id="array-boot-id"),
    ],
)
def test_a_damaged_spawn_identity_quarantines_with_no_status_and_the_status_decides(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], damage: dict[str, Any]
) -> None:
    """DL-582: a token that is not text or null, or a boot id that is not text, refuses
    `spawn.json`: with no status the attempt is quarantined and nothing replaces it; beside a
    readable status the status decides, with one log line."""
    alone, beside = tmp_path / "alone", tmp_path / "beside"
    dispatch = _left_open(alone)
    _spool(dispatch, "spawn.json", {**SPAWN, **damage})
    engine = _restart(alone)
    [outcome] = _outcomes(alone)
    assert outcome["cause"] == "quarantined" and outcome["status"]["note"].startswith(
        "spawn.json has "
    )
    assert engine.oracle.store.job["j"].on_hold and _ordinals(alone) == [1]
    dispatch = _left_open(beside)
    _spool(dispatch, "spawn.json", {**SPAWN, **damage})
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": ENDED})
    capfd.readouterr()
    engine = _restart(beside)
    job = engine.oracle.store.job["j"]
    assert (job.status, job.on_hold, _ordinals(beside)) == ("SUCCESS", False, [1])
    assert ": the start time and pid are unknown (DL-582)" in capfd.readouterr().err


def test_a_completion_with_a_missing_end_names_its_source(tmp_path: Path) -> None:
    """DL-582: a missing `ended_at` is a dropped one: the outcome record, the recovered feed
    and the `history` answer name it, and the end is the journal's time."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0})
    _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["status"]["dropped"] == ["ended_at"]
    [feed] = [b for _, k, b in rows(run_root) if k == "input" and b.get("source") == "reconcile"]
    assert (feed["payload"]["ended_at"], feed["payload"]["dropped"]) == (
        outcome["at"],
        ["ended_at"],
    )
    shown = _history_outcome(run_root)
    assert (shown["ended_at"], shown["dropped"]) == (outcome["at"], ["ended_at"])


def test_a_damaged_start_is_dropped_and_the_outcome_stands_at_a_restart(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", {**SPAWN, "started_at": "soon"})
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 3, "ended_at": ENDED})
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["outcome"] == "natural" and outcome["status"]["dropped"] == ["started_at"]
    assert "started_at" not in outcome["status"] and outcome["status"]["ended_at"] == ENDED
    assert engine.oracle.store.job["j"].status == "FAILURE" and _ordinals(run_root) == [1]
    assert "spawn.json started_at 'soon' is not a timestamp: dropped (DL-582)" in (
        capfd.readouterr().err
    )
    [row] = read_run_root(run_root)
    assert (row.status, row.exit_code, row.clock_source) == ("FAILURE", 3, "journal")
    assert _history_outcome(run_root)["dropped"] == ["started_at"]


@pytest.mark.parametrize(
    ("status", "why"),
    [
        pytest.param({"version": 2, "outcome": "exited", "exit_code": 0}, "has version 2", id="v2"),
        pytest.param("{not json", "is not JSON text", id="malformed"),
        pytest.param(
            '{"outcome": "exited", "exit_code": ' + "1" * 5000 + "}",
            "is not JSON text",
            id="int-too-long",
        ),
        pytest.param({"run_id": OTHER, "outcome": "exited"}, "reports run_id", id="another-run"),
        pytest.param({"run_number": 7, "outcome": "exited"}, "names job 'j' run 7", id="run-7"),
        pytest.param({"outcome": "exited", "exit_code": -1}, "exit_code -1", id="exit-minus-1"),
        pytest.param(
            {
                "outcome": "terminated",
                "cause": "parent lo$t",
                "observed": {"outcome": "exited", "exit_code": 0},
            },
            "has cause 'parent lo$t'",
            id="damaged-cause",
        ),
        pytest.param(
            {"outcome": "terminated", "cause": "parent lost", "observed": "garbled"},
            "has observed 'garbled'",
            id="garbled-observed",
        ),
    ],
)
def test_a_status_that_does_not_read_is_quarantined_at_a_restart(
    tmp_path: Path, status: object, why: str
) -> None:
    """The frozen protocol's promise: an existing status that does not read quarantines the
    attempt, one `unobservable` outcome with cause `quarantined`, the job held with the
    evidence and no replacement; the readable spawn's command pid is in the note. The offline
    history neither crashes nor invents an outcome: the held job's FAILURE, the spawn's start
    and no end."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", status)
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["cause"]) == ("unobservable", "quarantined")
    note = outcome["status"]["note"]
    assert note.startswith("status.json ") and why in note, note
    assert note.endswith("; spawn.json names command pid 4243"), note
    job = engine.oracle.store.job["j"]
    assert (job.status, job.on_hold, _ordinals(run_root)) == ("FAILURE", True, [1])
    assert engine.evidence["j"]["note"] == note
    [row] = read_run_root(run_root)
    assert (row.status, row.exit_code, row.ended_at) == ("FAILURE", None, None)
    assert (row.clock_source, row.started_at) == ("spool", datetime(2026, 7, 1, 8, 0, 1, 250000))


@pytest.mark.parametrize(
    "spawn",
    [
        pytest.param({"version": 3}, id="version"),
        pytest.param({**SPAWN, "command_pid": -1, "command_pgid": -1}, id="damaged-pid"),
    ],
)
def test_a_spawn_that_does_not_read_beside_a_readable_success_is_a_success_at_a_restart(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], spawn: dict[str, Any]
) -> None:
    """The status decides at a restart, as while the engine runs: a refused `spawn.json` costs
    the start time and the pid, one log line, and the job is neither held nor failed for it
    (DL-582)."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", spawn)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": ENDED})
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["outcome"] == "natural" and "started_at" not in outcome["status"]
    job = engine.oracle.store.job["j"]
    assert (job.status, job.on_hold, _ordinals(run_root)) == ("SUCCESS", False, [1])
    err = capfd.readouterr().err
    assert "dsl41: j.1.1: spawn.json has " in err
    assert ": the start time and pid are unknown (DL-582)" in err
    assert "quarantined" not in err


def test_a_spawn_that_does_not_read_with_no_status_is_quarantined(tmp_path: Path) -> None:
    """A refused `spawn.json` and no status: the records do not read, so one quarantine and no
    replacement (DL-433)."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", {"version": 3})
    engine = _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["cause"], outcome["status"]["note"]) == (
        "quarantined",
        "spawn.json has version 3; this build reads version 1 (DL-151)",
    )
    assert engine.oracle.store.job["j"].on_hold and _ordinals(run_root) == [1]


def test_two_refused_files_are_both_named_in_the_quarantine(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", {"version": 3})
    _spool(dispatch, "status.json", {"outcome": "terminated", "cause": "nonsense"})
    _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["status"]["note"] == (
        "spawn.json has version 3; this build reads version 1 (DL-151); status.json has cause"
        " 'nonsense' on a terminated record, which the wrapper does not write"
    )


@pytest.mark.parametrize("key", list(PIDS))
def test_a_spawn_without_a_key_quarantines_alone_and_the_status_decides_beside_it(
    tmp_path: Path, key: str
) -> None:
    """DL-582: `spawn.json` with a key the wrapper always writes removed does not read. With no
    status the attempt is quarantined and nothing replaces it; beside a readable status the
    status decides."""
    spawn = {k: v for k, v in SPAWN.items() if k != key}
    alone, beside = tmp_path / "alone", tmp_path / "beside"
    _spool(_left_open(alone), "spawn.json", spawn)
    engine = _restart(alone)
    [outcome] = _outcomes(alone)
    assert outcome["cause"] == "quarantined" and key in outcome["status"]["note"]
    assert engine.oracle.store.job["j"].on_hold and _ordinals(alone) == [1]
    dispatch = _left_open(beside)
    _spool(dispatch, "spawn.json", spawn)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": ENDED})
    engine = _restart(beside)
    job = engine.oracle.store.job["j"]
    assert (job.status, job.on_hold, _ordinals(beside)) == ("SUCCESS", False, [1])


def test_a_missing_status_with_a_readable_spawn_ended_with_the_engine(
    tmp_path: Path,
) -> None:
    """No file is absent, never refused: the attempt ended with the engine and, idempotent,
    runs again (DL-433)."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _restart(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["cause"]) == ("unobservable", "engine_death")
    assert _ordinals(run_root) == [1, 2]
    rows_ = read_run_root(run_root)
    assert [row.status for row in rows_] == ["RUNNING"]


class _Opens:
    """Every open of a spool file, by `os.open`, `io.open` (which `Path.open`,
    `Path.read_bytes` and `Path.read_text` use) or `builtins.open`, each kept as (name, whether
    it opened)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import builtins
        import io

        self.paths: list[tuple[str, bool]] = []
        for module, attribute in ((os, "open"), (io, "open"), (builtins, "open")):
            monkeypatch.setattr(module, attribute, self._counting(getattr(module, attribute)))

    def _counting(self, real: Any) -> Any:
        def counted(path: Any, *args: Any, **kwargs: Any) -> Any:
            where = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
            if Path(where).name not in ("spawn.json", "status.json"):
                return real(path, *args, **kwargs)
            try:
                result = real(path, *args, **kwargs)
            except OSError:
                self.paths.append((where, False))
                raise
            self.paths.append((where, True))
            return result

        return counted

    def seen(self, part: str = "") -> list[tuple[str, bool]]:
        """Each open of a path holding `part`, as (file name, whether it found the file)."""
        return sorted((Path(where).name, ok) for where, ok in self.paths if part in where)


def test_each_reader_opens_each_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each observation reads each file once, whatever API would make a second read, and the
    bytes read are the bytes decoded: the restart's catch-up and the offline history (the live
    adapter: `test_live_*`)."""
    run_root = tmp_path / "run"
    dispatch = _left_open(run_root)
    _spool(dispatch, "spawn.json", SPAWN)
    _spool(dispatch, "status.json", {"outcome": "exited", "exit_code": 0, "ended_at": ENDED})
    opens = _Opens(monkeypatch)
    _restart(run_root)
    assert opens.seen() == [("spawn.json", True), ("status.json", True)]
    opens.paths.clear()
    assert read_spool(Path(dispatch["spool"]), "j", 1, dispatch["attempt"]) is not None
    assert opens.seen() == [("spawn.json", True), ("status.json", True)]

    def builtin_read(path: Path) -> str:
        with open(path) as f:
            return f.read()

    for read in (Path.read_bytes, Path.read_text, builtin_read):
        opens.paths.clear()
        assert read(Path(dispatch["spool"]) / "status.json")  # the counter sees each API
        assert opens.seen() == [("status.json", True)]


# ------------------------------------------------------------------ while the engine runs


def _stopped(pid: int) -> bool:
    """Whether `pid` is stopped by a signal: state T in /proc on Linux, in `ps` on macOS."""
    if sys.platform.startswith("linux"):
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] == b"T"
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    )
    return out.stdout.strip().startswith("T")


async def _until(predicate: Any) -> None:
    async with asyncio.timeout(TIMEOUT_S):
        while not predicate():
            await asyncio.sleep(0.01)


def _live(
    run_root: Path, edit: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[Engine, list[tuple[str, bool]]]:
    """A live engine runs `j` (`true`) under the real wrapper, frozen after it wrote
    `status.json` and before it exits. `edit` changes the file, written by a rename as the
    wrapper writes it, or removes it; then the wrapper goes on and the adapter reads the file.
    The replacement attempt, where there is one, runs unfrozen. Answers the engine and each
    open the engine made of the first attempt's spool files (`_Opens.seen`): the polls of
    `spawn.json` before it was there, then one open of each file that found it."""
    monkeypatch.setenv(PAUSE_ENV, "post_status_pre_reap")
    opens = _Opens(monkeypatch)

    async def scenario() -> Engine:
        engine = start_run(
            lower_source(TEXT),
            run_root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=GRACE.grace_term_s)},
            hold_open=True,
            settings=GRACE,
        )
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        wrapper = None
        try:
            await _until(lambda: "j" in engine._job_attempt)
            facts = engine.attempt_facts(engine._job_attempt["j"])
            await _until(lambda: facts.launch is not None and facts.launch.proc is not None)
            assert facts.launch is not None and facts.launch.proc is not None
            wrapper = facts.launch.proc.pid
            assert engine.startup_env is not None
            engine.startup_env.pop(PAUSE_ENV)  # only the first wrapper is frozen
            status = facts.spool / "status.json"
            await _until(lambda: status.exists() and _stopped(wrapper))
            mine = len(opens.paths)
            record = json.loads(status.read_text())
            del opens.paths[mine:]  # the test's own read
            edited = edit(record)
            if edited is None:
                status.unlink()
            else:
                temporary = status.with_name(".status.json.test")
                temporary.write_bytes(
                    edited if isinstance(edited, bytes) else json.dumps(edited).encode()
                )
                temporary.replace(status)
            os.kill(wrapper, signal.SIGCONT)
            await _until(lambda: engine.oracle.store.job["j"].status in ("SUCCESS", "FAILURE"))
            await _until(lambda: not engine.attempts.unsettled())
        finally:
            if wrapper is not None:
                with suppress(ProcessLookupError):
                    os.kill(wrapper, signal.SIGCONT)
            stop = engine.request_stop()
            async with asyncio.timeout(TIMEOUT_S):
                await asyncio.wait({stop, loop})
                await loop
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()
        return engine

    engine = asyncio.run(scenario())
    return engine, [seen for seen in opens.seen("/j.1/1/") if seen != ("spawn.json", False)]


def test_live_exit_0_with_a_damaged_end_is_a_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """BUG-115 while the engine runs: no rerun, no engine failure; the end is the journal's
    time, labelled in the outcome record. The status is read once."""
    run_root = tmp_path / "run"
    engine, opened = _live(run_root, lambda r: {**r, "ended_at": "yesterday"}, monkeypatch)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["status"]["dropped"]) == ("natural", ["ended_at"])
    assert engine.oracle.store.job["j"].status == "SUCCESS" and _ordinals(run_root) == [1]
    assert opened == [("spawn.json", True), ("status.json", True)], opened
    assert (
        "status.json ended_at 'yesterday' is not a timestamp: dropped, so the attempt's end is"
        " the journal's time (DL-582)"
    ) in capfd.readouterr().err
    [row] = read_run_root(run_root)
    assert (row.status, row.clock_source) == ("SUCCESS", "journal")


@pytest.mark.parametrize(
    ("edit", "why"),
    [
        pytest.param(lambda r: {**r, "version": 2}, "has version 2", id="v2"),
        pytest.param(lambda r: b"{not json", "is not JSON text", id="malformed"),
        pytest.param(lambda r: {**r, "run_id": OTHER}, "reports run_id", id="another-run"),
        pytest.param(
            lambda r: {**r, "outcome": "terminated", "cause": "parent lo$t", "observed": None},
            "has cause 'parent lo$t'",
            id="damaged-cause",
        ),
        pytest.param(lambda r: {**r, "exit_code": -1}, "has exit_code -1", id="exit-minus-1"),
        pytest.param(
            lambda r: {**r, "outcome": "terminated", "cause": "parent lost", "observed": "x"},
            "has observed 'x'",
            id="garbled-observed",
        ),
        pytest.param(lambda r: None, None, id="missing"),
    ],
)
def test_live_a_status_that_does_not_read_is_read_as_no_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    edit: Any,
    why: str | None,
) -> None:
    """While the engine runs, a status that does not read takes the lost wrapper's path (DL-582):
    one log line, the attempt `unobservable` with cause `wrapper_lost`, and the interruption
    rule runs the idempotent job again. A record of another run is refused, and the engine
    runs on. A missing status takes the same path, with no refusal line."""
    run_root = tmp_path / "run"
    engine, opened = _live(run_root, edit, monkeypatch)
    first, *rest = _outcomes(run_root)
    assert (first["outcome"], first["cause"]) == ("unobservable", "wrapper_lost")
    assert [b["outcome"] for b in rest] == ["natural"]
    assert engine.oracle.store.job["j"].status == "SUCCESS" and _ordinals(run_root) == [1, 2]
    assert opened == [("spawn.json", True), ("status.json", why is not None)], opened
    err = capfd.readouterr().err
    assert "dsl41: j.1.1: the wrapper exited with no record" in err
    if why is None:
        assert "it is read as no record" not in err
    else:
        assert f"dsl41: j.1.1: status.json {why}" in err and "it is read as no record" in err
    rows_ = read_run_root(run_root)
    assert [row.status for row in rows_] == ["SUCCESS"]


def _stand_in(tmp_path: Path, spawn: dict[str, Any]) -> Path:
    """A wrapper stand-in: it reads its spec line, writes `spawn.json` with `spawn` over the
    attempt's identity and a readable exit 0 `status.json`, each by a rename as the wrapper
    writes them, and exits."""
    script = tmp_path / "stand_in.py"
    script.write_text(
        "import json, os, sys\n"
        "spec = json.loads(sys.stdin.readline())\n"
        "identity = {k: spec[k] for k in ('run_id', 'job', 'run_number')}\n"
        "pids = {k: os.getpid() for k in ('wrapper_pid', 'command_pid', 'command_pgid')}\n"
        "pids |= {'wrapper_start_time': None, 'command_start_time': None, 'boot_id': 'b'}\n"
        f"records = {{'spawn.json': {{**identity, **pids, **{spawn!r}}},\n"
        f"    'status.json': {{**identity, 'outcome': 'exited', 'exit_code': 0,"
        f" 'ended_at': {ENDED!r}}}}}\n"
        "for name, record in records.items():\n"
        "    temporary = os.path.join(spec['run_dir'], '.' + name)\n"
        "    with open(temporary, 'w') as out:\n"
        "        json.dump(record, out)\n"
        "    os.replace(temporary, os.path.join(spec['run_dir'], name))\n"
    )
    return script


def _live_stand_in(run_root: Path) -> Engine:
    async def scenario() -> Engine:
        engine = start_run(
            lower_source(TEXT),
            run_root,
            clock=RealClock(),
            adapters={"CMD": LocalCommandAdapter(grace_seconds=GRACE.grace_term_s)},
            hold_open=True,
            settings=GRACE,
        )
        engine.inject(Event(at=engine.clock.now(), kind="STARTJOB", payload={"job": "j"}))
        loop = asyncio.create_task(engine.run_until_quiescent(datetime.max))
        try:
            await _until(lambda: engine.oracle.store.job["j"].status == "SUCCESS")
            await _until(lambda: not engine.attempts.unsettled())
        finally:
            stop = engine.request_stop()
            async with asyncio.timeout(TIMEOUT_S):
                await asyncio.wait({stop, loop})
                await loop
            await engine.shutdown()
            assert engine.journal is not None
            engine.journal.close()
        return engine

    return asyncio.run(scenario())


def test_live_a_damaged_start_is_dropped_and_the_outcome_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from dsl41 import runner_adapters

    monkeypatch.setattr(runner_adapters, "_WRAPPER_PATH", _stand_in(tmp_path, {"started_at": 7}))
    run_root = tmp_path / "run"
    _live_stand_in(run_root)
    [outcome] = _outcomes(run_root)
    assert (outcome["outcome"], outcome["status"]["dropped"]) == ("natural", ["started_at"])
    assert "started_at" not in outcome["status"] and outcome["status"]["ended_at"] == ENDED
    assert _ordinals(run_root) == [1]
    assert "dsl41: j.1.1: spawn.json started_at 7 is not a timestamp: dropped" in (
        capfd.readouterr().err
    )
    [row] = read_run_root(run_root)
    assert (row.status, row.clock_source) == ("SUCCESS", "journal")


def test_live_a_spawn_of_another_run_is_refused_and_the_status_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """While the engine runs, a `spawn.json` that does not read is read again at each poll and
    refused at the wrapper's exit with one log line (DL-582): it posts no spawn, the readable
    status decides, and the engine runs on."""
    from dsl41 import runner_adapters

    monkeypatch.setattr(runner_adapters, "_WRAPPER_PATH", _stand_in(tmp_path, {"run_id": OTHER}))
    run_root = tmp_path / "run"
    _live_stand_in(run_root)
    [outcome] = _outcomes(run_root)
    assert outcome["outcome"] == "natural" and "started_at" not in outcome["status"]
    assert _ordinals(run_root) == [1]
    err = capfd.readouterr().err
    assert f"dsl41: j.1.1: spawn.json reports run_id {OTHER!r}" in err, err
    assert ": the start time and pid are unknown (DL-582)" in err
