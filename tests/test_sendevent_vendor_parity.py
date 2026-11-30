"""The vendor's sendevent forms against a running engine: `-E EVENT`, the `JOB_*` names of the
hold, ice and noexec events (runner-design ss10), the trimmed `-G` and `SET_GLOBAL
NAME=DELETE` (SEM-08)."""

from __future__ import annotations

import json
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dsl41.cli import app
from dsl41.runner_journal import oracle_rows, read_journal, read_snapshot, replay_store
from dsl41.runner_store import SqliteStore
from test_main_config import config_file
from test_main_config_restart import cli_engine

pytestmark = pytest.mark.usefixtures("cli_env")

#: H's condition reads a global nothing sets, so taking H off hold starts nothing
_FLAGS_ESTATE = (
    "insert_job: H\njob_type: c\ncommand: true\nmachine: localhost\ncondition: v(NEVER) = 1\n"
)

#: G is declared; R reads it beside n(Z), which holds while Z never runs, so R starts only
#: when an edge on G or Z looks at it again
_GLOBALS_ESTATE = (
    "insert_global: G\nvalue: go\n\n"
    "insert_job: Z\njob_type: c\ncommand: true\nmachine: localhost\n"
    "condition: v(NEVER) = 1\n\n"
    "insert_job: R\njob_type: c\ncommand: true\nmachine: localhost\n"
    "condition: v(G) = go | n(Z)\n"
)

#: G is declared and no job reads it, so a set or a delete of G starts nothing and the
#: engine is quiet whenever a test stops it
_QUIET_GLOBALS_ESTATE = (
    "insert_global: G\nvalue: go\n\n"
    "insert_job: Z\njob_type: c\ncommand: true\nmachine: localhost\n"
    "condition: v(NEVER) = 1\n"
)


def _cli(*arguments: str) -> Any:
    return CliRunner().invoke(app, list(arguments))


def _estate(root: Path, text: str) -> Path:
    (root / "a.jil").write_text(text)
    return config_file(root)


def _sent(socket: Path, *arguments: str) -> Any:
    return _cli("sendevent", *arguments, "-S", str(socket))


def _send(socket: Path, *arguments: str) -> dict[str, Any]:
    result = _sent(socket, *arguments)
    assert result.exit_code == 0, result.output
    answer: dict[str, Any] = json.loads(result.stdout)
    return answer


def _query(socket: Path, *arguments: str) -> dict[str, Any]:
    result = _cli("query", *arguments, "-S", str(socket))
    assert result.exit_code == 0, result.output
    answer: dict[str, Any] = json.loads(result.stdout)
    return answer


def _global(socket: Path, name: str) -> dict[str, Any]:
    answer: dict[str, Any] = _query(socket, "global", "--name", name)["globals"][name]
    return answer


def _row(socket: Path, job: str) -> dict[str, Any]:
    row: dict[str, Any] = _query(socket, "status", "--json")["jobs"][job]
    return row


@pytest.mark.parametrize(
    ("vendor", "flag", "value"),
    [
        ("JOB_ON_HOLD", "on_hold", True),
        ("JOB_OFF_HOLD", "on_hold", False),
        ("JOB_ON_ICE", "on_ice", True),
        ("JOB_OFF_ICE", "on_ice", False),
        ("JOB_ON_NOEXEC", "on_noexec", True),
        ("JOB_OFF_NOEXEC", "on_noexec", False),
    ],
)
def test_a_vendor_event_name_sends_dsl41s_event(
    short_root: Path, vendor: str, flag: str, value: bool
) -> None:
    """Each `JOB_*` name, given as the vendor gives it with `-E`, sends the event dsl41 names
    without the prefix. The reply and the journal carry dsl41's name. An `OFF` name is sent
    after its `ON`, given positionally, so it has a flag to clear."""
    path = _estate(short_root, _FLAGS_ESTATE)
    socket = short_root / "run" / "control.sock"
    ours = vendor.removeprefix("JOB_")
    with cli_engine(path):
        if ours.startswith("OFF_"):
            _send(socket, "ON_" + ours.removeprefix("OFF_"), "-J", "H")
            assert _row(socket, "H")[flag] is True
        answer = _send(socket, "-E", vendor, "-J", "H")
        assert answer["kind"] == ours and answer["decision"] == "applied"
        row = _row(socket, "H")
        assert row[flag] is value
        assert row["status"] == "INACTIVE" and row["run_number"] == 0
    kinds = [r.get("kind") for r in read_journal(short_root / "run") if r.get("kind")]
    assert ours in kinds and vendor not in kinds


def test_the_sendevent_help_lists_both_forms_and_an_unknown_name_is_refused(
    short_root: Path,
) -> None:
    """The help names `[EVENT]`, `-E` and both spellings of the flag events. The event is given
    once: both forms, neither, or a repeated `-E` or `--event` is refused before any socket
    is read, and a held job stays held. An unknown `JOB_*` name reaches the engine and is
    refused there."""
    helped = _cli("sendevent", "--help")
    assert helped.exit_code == 0, helped.output
    assert "[EVENT]" in helped.stdout and "-E" in helped.stdout
    for name in ("ON_ICE", "OFF_ICE", "ON_HOLD", "OFF_HOLD", "ON_NOEXEC", "OFF_NOEXEC"):
        assert f" {name}," in helped.stdout or f" {name} " in helped.stdout
        assert f"JOB_{name}" in helped.stdout
    assert "DELETE" in helped.stdout
    nowhere = short_root / "none.sock"
    for twice in (
        ("STARTJOB", "-E", "STARTJOB"),
        (),
        ("-E", "JOB_ON_HOLD", "-E", "JOB_OFF_HOLD"),
        ("-E", "JOB_ON_HOLD", "--event", "JOB_OFF_HOLD"),
    ):
        refused = _sent(nowhere, *twice, "-J", "H")
        assert refused.exit_code == 2, refused.output
        assert "give the event once: as EVENT or as -E EVENT" in refused.output
    path = _estate(short_root, _FLAGS_ESTATE)
    socket = short_root / "run" / "control.sock"
    with cli_engine(path):
        refused = _sent(socket, "-E", "JOB_ON_FIRE", "-J", "H")
        assert refused.exit_code == 2, refused.output
        assert "JOB_ON_FIRE" in refused.output
        assert _row(socket, "H")["on_hold"] is False
        _send(socket, "-E", "JOB_ON_HOLD", "-J", "H")
        repeated = _sent(socket, "-E", "JOB_ON_HOLD", "-E", "JOB_OFF_HOLD", "-J", "H")
        assert repeated.exit_code == 2, repeated.output
        assert "give the event once" in repeated.output
        assert _row(socket, "H")["on_hold"] is True


def test_sem08_set_global_delete_removes_the_global_through_a_restart(short_root: Path) -> None:
    """SEM-08: `NAME=DELETE` deletes the global. A condition then reads it as never set, the
    jobs that read it are looked at again, `query global` and `explain` show it absent, a
    name with no row deletes and changes no global, and other spellings are values. A restart
    from the shutdown snapshot does not seed the declared global again."""
    path = _estate(short_root, _GLOBALS_ESTATE)
    socket = short_root / "run" / "control.sock"
    with cli_engine(path):
        assert _global(socket, "G") == {"present": True, "value": "go", "state_rev": 1}
        (atom,) = [a for a in _query(socket, "explain", "--job", "R")["atoms"] if "actual" in a]
        assert atom["true"] is True and atom["actual"] == "go"
        assert _row(socket, "R")["run_number"] == 0
        answer = _send(socket, "SET_GLOBAL", "-G", "G=DELETE")
        assert answer["decision"] == "applied"
        assert answer["revisions"]["global:G"] == 0
        assert _global(socket, "G") == {"present": False, "value": None, "state_rev": 0}
        (atom,) = [a for a in _query(socket, "explain", "--job", "R")["atoms"] if "actual" in a]
        assert atom["true"] is False and atom["actual"] is None
        # the delete looked at R again; n(Z) holds, so R started
        deadline = time.monotonic() + 10
        while _row(socket, "R")["status"] != "SUCCESS":
            assert time.monotonic() < deadline, _row(socket, "R")
            time.sleep(0.02)
        assert _row(socket, "R")["run_number"] == 1
        quiet = _send(socket, "SET_GLOBAL", "-G", "NOPE=DELETE")
        assert quiet["decision"] == "applied" and quiet["revisions"] == {}
        assert _global(socket, "NOPE") == {"present": False, "value": None, "state_rev": 0}
        for name, value in (("A", "DELETED"), ("B", "delete"), ("C", "")):
            _send(socket, "SET_GLOBAL", "-G", f"{name}={value}")
            assert _global(socket, name) == {"present": True, "value": value, "state_rev": 1}
    with cli_engine(path):
        assert _global(socket, "G") == {"present": False, "value": None, "state_rev": 0}
        assert _global(socket, "A") == {"present": True, "value": "DELETED", "state_rev": 1}
        assert _row(socket, "R")["run_number"] == 1
    sets = [r for r in read_journal(short_root / "run") if r.get("kind") == "SET_GLOBAL"]
    assert {"name": "G", "value": "DELETE"} in [r.get("payload") for r in sets]


def test_sem08_a_deleted_globals_revision_never_matches_again(short_root: Path) -> None:
    """SEM-08: a positive revision read before a delete never matches the global again. G is
    read at revision 1 and deleted. After a restart from the shutdown snapshot it is still
    absent at 0, so `--expect 0` creates it, at revision 2; a request pinned to the revision
    read before the delete is rejected, before and after a second restart. A replay of the
    journal from genesis, which checks each decision's revisions, ends in the snapshot's
    rows. No job reads G, so every stop finds the engine quiet and each revisions map is
    exact."""
    path = _estate(short_root, _QUIET_GLOBALS_ESTATE)
    socket = short_root / "run" / "control.sock"
    with cli_engine(path):
        assert _global(socket, "G")["state_rev"] == 1
        _send(socket, "SET_GLOBAL", "-G", "G=DELETE")
    with cli_engine(path):
        assert _global(socket, "G") == {"present": False, "value": None, "state_rev": 0}
        created = _send(socket, "SET_GLOBAL", "-G", "G=red", "--expect", "0")
        assert created["revisions"] == {"global:G": 2}
        stale = _sent(socket, "SET_GLOBAL", "-G", "G=blue", "--expect", "1")
        assert stale.exit_code == 3, stale.output
        assert _global(socket, "G") == {"present": True, "value": "red", "state_rev": 2}
    with cli_engine(path):
        stale = _sent(socket, "SET_GLOBAL", "-G", "G=blue", "--expect", "1")
        assert stale.exit_code == 3, stale.output
        _send(socket, "SET_GLOBAL", "-G", "G=DELETE")
    with closing(SqliteStore(short_root / "run" / "engine.db", read_only=True)) as store:
        snapshot = read_snapshot(store, where="test")
        replayed = replay_store(store, where="test")
    assert snapshot is not None and replayed.anchor is None
    assert snapshot.rows.global_tombstones == {"G": 2}
    rows = oracle_rows(replayed.oracle)
    assert rows["globals_"] == {
        name: row.model_dump() for name, row in snapshot.rows.globals_.items()
    }
    assert rows["global_tombstones"] == {"G": 2}


def test_sem08_spaces_around_the_name_and_the_value_are_dropped(short_root: Path) -> None:
    """SEM-08: the vendor ignores leading and trailing spaces in `-G`, so the client drops
    them around the name and the value; a space inside the value is kept. `G= DELETE `
    deletes. No job reads G, so the stop finds the engine quiet."""
    path = _estate(short_root, _QUIET_GLOBALS_ESTATE)
    socket = short_root / "run" / "control.sock"
    with cli_engine(path):
        _send(socket, "SET_GLOBAL", "-G", " X = x ")
        assert _global(socket, "X") == {"present": True, "value": "x", "state_rev": 1}
        _send(socket, "SET_GLOBAL", "-G", "Y= a b ")
        assert _global(socket, "Y")["value"] == "a b"
        _send(socket, "SET_GLOBAL", "-G", "G= DELETE ")
        assert _global(socket, "G")["present"] is False
    payloads = [
        r.get("payload") for r in read_journal(short_root / "run") if r.get("kind") == "SET_GLOBAL"
    ]
    assert {"name": "G", "value": "DELETE"} in payloads
