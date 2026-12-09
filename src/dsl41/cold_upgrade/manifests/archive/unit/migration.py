"""Change the private archive's layout while preserving its existing root and record bytes."""

import json


def migrate(ctx):
    cutover = json.loads(ctx.sql("cutover.json"))
    [(source_layout,)] = ctx.query("SELECT value FROM meta WHERE key = 'layout'")
    roots = ctx.query("SELECT root_id, state_version FROM roots")
    [(max_archived,)] = ctx.query("SELECT MAX(seq) FROM records")
    if source_layout != "dsl41-archive-content-1" or roots != [(cutover["root_id"], "29")]:
        raise ValueError("private archive belongs to another root or layout")
    [(on_line,)] = ctx.query(
        "SELECT COUNT(*) FROM line_records WHERE root_id = ? AND seq BETWEEN ? AND ? AND state = 'on line'",
        (cutover["root_id"], cutover["first_source_seq"], cutover["last_source_seq"]),
    )
    if (
        max_archived != cutover["last_source_seq"]
        or on_line != cutover["last_source_seq"] - cutover["first_source_seq"] + 1
    ):
        raise ValueError("archive does not preserve the eligible v29 journal on line")
    ctx.execute(
        """CREATE TABLE archive_cutovers (
            root_id TEXT PRIMARY KEY,
            source_state TEXT NOT NULL,
            target_state TEXT NOT NULL,
            last_source_seq INTEGER NOT NULL
        )"""
    )
    ctx.execute(
        "INSERT INTO archive_cutovers VALUES (?, ?, ?, ?)",
        (cutover["root_id"], "29", "30", cutover["last_source_seq"]),
    )
    ctx.execute(
        """CREATE VIEW record_state AS
            SELECT record.root_id, record.seq, record.digest,
                   CASE WHEN record.seq > cut.last_source_seq THEN cut.target_state
                        ELSE root.state_version END AS state_version
            FROM records AS record JOIN roots AS root USING (root_id)
            LEFT JOIN archive_cutovers AS cut USING (root_id)"""
    )
    ctx.execute("UPDATE meta SET value = ? WHERE key = 'layout'", ("dsl41-archive-content-2",))
