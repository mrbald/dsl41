"""Damage the evidence independently of the Rocky service drill (DL-389, DL-601)."""

import importlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

DRILL = Path(__file__).resolve().parents[1] / "scripts/offline/drill"


@pytest.fixture(scope="module")
def modules():
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(DRILL))
        for name in ("check", "run"):
            patch.delitem(sys.modules, name, raising=False)
        try:
            yield importlib.import_module("run"), importlib.import_module("check")
        finally:
            for name in ("check", "run"):
                sys.modules.pop(name, None)


def test_source_distinguishes_tag_with_same_version(modules, tmp_path):
    driver, _ = modules
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="2.1.0"\n')
    ledger = tmp_path / "src/dsl41/runner_ledger.py"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("STATE_MACHINE_VERSION = 28\n")
    with pytest.raises(ValueError, match="writing state 29"):
        driver.source(tmp_path, "2.1.0", 29)
    ledger.write_text("STATE_MACHINE_VERSION = 29\n")
    driver.source(tmp_path, "2.1.0", 29)
    with pytest.raises(ValueError, match="expected 2.2.0"):
        driver.source(tmp_path, "2.2.0", 29)


def test_mismatched_release_refuses_before_build(modules, tmp_path):
    driver, _ = modules
    (tmp_path / "SHA256SUMS").write_text("0" * 64 + "  wheel.whl\n")
    with pytest.raises(ValueError, match="checksums"):
        driver.release(tmp_path)


def test_existing_output_and_foreign_container_refused(modules, tmp_path, monkeypatch):
    driver, _ = modules
    with pytest.raises(FileExistsError):
        driver.Drill(tmp_path)
    drill = driver.Drill(tmp_path / "fresh")
    drill.image = "b" * 64
    calls = []

    def fake(*args, **kwargs):
        calls.append(args[1])
        if args[1] == "create":
            return "a" * 64
        return json.dumps([{"Id": "a" * 64, "Config": {"Labels": {driver.LABEL: "foreign"}}}])

    monkeypatch.setattr(drill, "run", fake)
    with pytest.raises(ValueError, match="foreign"):
        with drill.container("service"):
            pytest.fail("started a foreign container")
    assert "rm" not in calls and "start" not in calls


def test_receipt_and_selected_link_are_independent(modules, tmp_path):
    _, checker = modules
    manifest = tmp_path / "old-manifest.json"
    manifest.write_text('{"version":"2.1.0","target":{}}')
    with pytest.raises(FileNotFoundError):
        checker.receipt(tmp_path, "old", "2.1.0")
    sha = checker.digest(manifest)
    candidate = "/opt/dsl41/.venvs/2.1.0-base-" + sha[:20]
    (tmp_path / "old-receipt.json").write_text(
        json.dumps(dict(candidate=candidate, profile="base", target={}, manifest_sha256=sha))
    )
    link = tmp_path / "old-active"
    link.write_text("/other")
    with pytest.raises(ValueError, match="link"):
        checker.receipt(tmp_path, "old", "2.1.0")
    link.write_text(candidate)
    checker.receipt(tmp_path, "old", "2.1.0")


def test_clean_fixture_and_lost_or_changed_journal(modules, tmp_path):
    _, checker = modules
    path = tmp_path / "old.db"
    sql = Path(__file__).parent / "fixtures/state29/real/run/engine.sql"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(sql.read_text())
    before = checker.stopped(path, 29)
    meta, rows = before
    new = dict(meta, state_version="30", cutover_state="29", cutover_seq=str(rows[-1][0]))
    checker.converted(before, (new, rows, rows[-2][0], {}), True)
    for changed in (rows[1:], rows[:-1], list(reversed(rows))):
        with pytest.raises(ValueError, match="prefix"):
            checker.converted(before, (new, changed, rows[-2][0], {}))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("delete from journal where seq=?", (rows[-1][0],))
    with pytest.raises(ValueError, match="unclean"):
        checker.stopped(path, 29)


def test_one_conversion_at_backup_tail(modules):
    _, checker = modules
    line = "run root converted from state 29 to state 30; the cut is seq 5 (DL-601)\n"
    log = "engine stopped: clean_shutdown\n" * 3 + "engine running: state 30\n" * 2 + line
    checker.lifecycle(log, 5)
    with pytest.raises(ValueError, match="conversion"):
        checker.lifecycle(log + line, 5)
    with pytest.raises(ValueError, match="cut"):
        checker.lifecycle(log, 4)


def test_both_rpms_required_even_with_valid_subset(modules, tmp_path):
    driver, checker = modules
    names = [f"dsl41-offline-{v}-1.el8.aarch64.rpm" for v in ("2.1.0", "2.2.0")]
    sums = tmp_path / "SHA256SUMS"
    lines = []
    for name in names:
        path = tmp_path / name
        path.write_bytes(name.encode())
        lines.append(f"{checker.digest(path)}  {name}\n")
    sums.write_text(lines[0])
    with pytest.raises(ValueError, match="missing RPM"):
        driver.packages(tmp_path, "aarch64")
    sums.write_text("".join(lines))
    driver.packages(tmp_path, "aarch64")
    with pytest.raises(ValueError, match="unexpected RPM"):
        driver.packages(tmp_path, "x86_64")
    (tmp_path / names[0]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="RPM changed"):
        driver.packages(tmp_path, "aarch64")


def test_history_cannot_lose_or_repeat_run_one(modules, tmp_path):
    _, checker = modules
    path = tmp_path / "final.json"
    for numbers in ([2], [2, 1, 1], [1, 1], [2, 1]):
        rows = [{"row": {"status": "SUCCESS", "exit_code": 0, "run_number": n}} for n in numbers]
        path.write_text(
            json.dumps(dict(runs=rows, ok=True, job="probe", more=False, incomplete=[]))
        )
        if numbers == [2, 1]:
            assert checker.history(tmp_path, "final", [2, 1]) == rows[1]
        else:
            with pytest.raises(ValueError, match="unexpected runs"):
                checker.history(tmp_path, "final", [2, 1])


@pytest.mark.parametrize("stop_fails", [False, True])
def test_failed_exec_keeps_container_and_first_error(
    modules, tmp_path, monkeypatch, capsys, stop_fails
):
    driver, _ = modules
    drill = driver.Drill(tmp_path / "out")
    drill.image = "b" * 64
    cid = "a" * 64
    calls = []

    def fake(*args, **kwargs):
        calls.append(args[1])
        if args[1] == "create":
            return cid
        if args[1] == "inspect":
            return json.dumps(
                [
                    {
                        "Id": cid,
                        "Config": {"Labels": {driver.LABEL: drill.token}},
                        "Image": drill.image,
                        "Mounts": [],
                        "HostConfig": {"NetworkMode": "none"},
                    }
                ]
            )
        if "service.sh" in args:
            raise RuntimeError("service refused")
        if args[1] == "stop" and stop_fails:
            raise OSError("stop failed")

    monkeypatch.setattr(drill, "run", fake)
    with pytest.raises(RuntimeError, match="service refused"):
        drill.stage("service", [], ["evidence"])
    assert calls[-2:] == ["inspect", "stop"]
    assert "rm" not in calls and "cp" not in calls
    err = capsys.readouterr().err
    assert cid in err and drill.token in err
    assert ("stop failed" in err) == stop_fails


def test_changed_identity_cut_and_missing_restart(modules, tmp_path):
    _, checker = modules
    before = ({"root_id": "root", "baseline_id": "base"}, [(5,)])
    meta = dict(before[0], state_version="30", cutover_state="29", cutover_seq="5")
    for change, reason in [
        ({"root_id": "different"}, "identity"),
        ({"cutover_seq": "4"}, "cut"),
        ({}, "restart"),
    ]:
        with pytest.raises(ValueError, match=reason):
            checker.converted(before, (meta | change, before[1], 4, {}))
    path = tmp_path / "before.db"
    path.with_suffix(".db-wal").write_bytes(b"unsettled")
    with pytest.raises(ValueError, match="WAL"):
        checker.store(path)
