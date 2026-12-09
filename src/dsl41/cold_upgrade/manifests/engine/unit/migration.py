"""Convert the already-validated, stopped v29 store and make the one-time public cut."""

import json
from hashlib import sha256

TARGET_STATE = 30


def migrate(ctx):
    cutover = json.loads(ctx.sql("cutover.json"))
    [(source,)] = ctx.query("SELECT value FROM meta WHERE key = 'state_version'")
    [(cut, version, data)] = ctx.query(
        "SELECT seq, state_version, data FROM snapshots ORDER BY seq DESC LIMIT 1"
    )
    [(root,)] = ctx.query("SELECT value FROM meta WHERE key = 'root_id'")
    if (source, version, root, sha256(data).hexdigest()) != (
        cutover.get("pending_state", "29"),
        29,
        cutover["root_id"],
        cutover["source_digest"],
    ):
        raise ValueError("live conversion v29 snapshot or root binding changed")
    if "pending_state" not in cutover:
        ctx.execute("UPDATE meta SET value = ? WHERE key = 'state_version'", (str(TARGET_STATE),))
    ctx.execute(
        "UPDATE snapshots SET state_version = ?, data = ? WHERE seq = ?",
        (TARGET_STATE, ctx.sql("snapshot.json").encode(), cut),
    )
    ctx.execute("DELETE FROM snapshots WHERE seq < ?", (cut,))
    ctx.execute("DELETE FROM journal WHERE seq < ?", (cut,))
    newest = ctx.query(
        "SELECT seq, n FROM transitions WHERE seq < ? ORDER BY seq DESC, n DESC LIMIT 1",
        (cut,),
    )
    if newest:
        ctx.execute(
            "INSERT INTO transitions_pruned(one, seq, n) VALUES (1, ?, ?)"
            " ON CONFLICT(one) DO UPDATE SET seq = excluded.seq, n = excluded.n"
            " WHERE (excluded.seq, excluded.n) > (transitions_pruned.seq, transitions_pruned.n)",
            newest[0],
        )
    ctx.execute("DELETE FROM transitions WHERE seq < ?", (cut,))
    ctx.execute("DELETE FROM job_runs WHERE seq < ?", (cut,))
    ctx.execute("DELETE FROM job_records WHERE seq < ?", (cut,))
    for table in ("transitions_coverage", "history_coverage"):
        ctx.execute(f"DELETE FROM {table} WHERE last_seq < ?", (cut,))
        ctx.execute(f"UPDATE {table} SET first_seq = ? WHERE first_seq < ?", (cut, cut))
