"""Independent evidence checks for the synthetic single-job RPM rehearsal (DL-601)."""

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def store(path):
    wal = Path(f"{path}-wal")
    require(not wal.exists() or wal.stat().st_size == 0, f"unsettled WAL: {path}")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require(db.execute("pragma integrity_check").fetchall() == [("ok",)], f"bad store: {path}")
        meta = dict(db.execute("select key,value from meta"))
        rows = list(db.execute("select * from journal order by seq"))
        snapshot = db.execute(
            "select seq,state_version,data from snapshots order by seq desc limit 1"
        ).fetchone()
        require(rows and snapshot, f"missing journal or snapshot: {path}")
        seq, version, data = snapshot
        document = json.loads(data)
        require(
            str(version) == meta["state_version"] and document["state_version"] == version,
            f"snapshot version mismatch: {path}",
        )
        return meta, rows, seq, document


def stopped(path, state):
    meta, rows, seq, doc = store(path)
    tail = [json.loads(row[-1]) for row in rows[-2:]]
    require(meta["state_version"] == str(state), "wrong stopped state")
    require(
        len(tail) == 2
        and rows[-2][0] == seq
        and rows[-2][2] == "engine"
        and rows[-1][0] == seq + 1
        and rows[-1][2] == "engine"
        and tail[0]["event"] == "clean_shutdown"
        and tail[1]["event"] == "snapshot"
        and tail[1]["seq"] == seq,
        "unclean stop",
    )
    frontier = doc["frontiers"]
    require(
        doc["update"] is None
        and not doc["open"]["attempts"]
        and frontier["committed_index"] == frontier["applied_index"],
        "unfinished work",
    )
    return meta, rows


def converted(before, after, first=False):
    original, previous = before
    meta, rows, seq, _ = after
    cut = previous[-1][0]
    require(
        meta["state_version"] == "30"
        and meta["cutover_state"] == "29"
        and meta["cutover_seq"] == str(cut),
        "wrong cut",
    )
    require(all(original[k] == meta[k] for k in ("root_id", "baseline_id")), "identity changed")
    require(rows[: len(previous)] == previous, "journal prefix changed")
    if first:
        require(seq == cut - 1, "expected converted snapshot")
    else:
        require(seq > cut, "missing restart snapshot")


def history(folder, name, numbers):
    response = read(folder / f"{name}.json")
    runs = response["runs"]
    require(
        response["ok"]
        and response["job"] == "probe"
        and not response["more"]
        and not response["incomplete"],
        "incomplete history",
    )
    require(
        [r["row"]["run_number"] for r in runs] == numbers
        and all(r["row"]["status"] == "SUCCESS" and r["row"]["exit_code"] == 0 for r in runs),
        f"unexpected runs: {name}",
    )
    return runs[-1]


def receipt(folder, side, version):
    manifest = folder / f"{side}-manifest.json"
    data = read(manifest)
    record = read(folder / f"{side}-receipt.json")
    candidate = f"/opt/dsl41/.venvs/{version}-base-{digest(manifest)[:20]}"
    require(
        data["version"] == version
        and record["profile"] == "base"
        and record["target"] == data["target"]
        and record["candidate"] == candidate
        and record["manifest_sha256"] == digest(manifest),
        "wrong receipt",
    )
    require((folder / f"{side}-active").read_text().strip() == candidate, "wrong active link")


def lifecycle(log, cut):
    expected = f"run root converted from state 29 to state 30; the cut is seq {cut} (DL-601)"
    require(log.count("run root converted") == 1 and expected in log, "conversion count or cut")
    require(
        log.count("engine stopped: clean_shutdown") == 3
        and log.count("engine running: state 30") == 2,
        "unexpected service lifecycle",
    )


def check(folder):
    receipt(folder, "old", "2.1.0")
    receipt(folder, "new", "2.2.0")
    before = stopped(folder / "old.db", 29)
    cut = before[1][-1][0]
    run = history(folder, "before", [1])
    for name in ("first", "second", "final"):
        converted(before, store(folder / f"{name}.db"), name == "first")
        require(history(folder, name, [2, 1] if name == "final" else [1]) == run, "history changed")
    stopped(folder / "final.db", 30)
    lifecycle((folder / "unit.log").read_text(), cut)
    print(
        f"State 29 to 30 at seq {cut}. Preserved {len(before[1])} rows and run 1. Run 2 succeeded."
    )


if __name__ == "__main__":
    folder = Path(sys.argv[2])
    if sys.argv[1] == "before":
        stopped(folder / "old.db", 29)
        history(folder, "before", [1])
    elif sys.argv[1] in ("first", "second"):
        with closing(sqlite3.connect(Path(sys.argv[3]).as_uri() + "?mode=ro", uri=True)) as db:
            with closing(sqlite3.connect(folder / f"{sys.argv[1]}.db")) as copy:
                db.backup(copy)
        converted(
            stopped(folder / "old.db", 29),
            store(folder / f"{sys.argv[1]}.db"),
            sys.argv[1] == "first",
        )
    else:
        check(folder)
