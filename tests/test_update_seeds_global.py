"""An update sets a global its estate newly declares (SEM-08, DL-579).

A name the candidate declares with `insert_global`, the live estate did not, and no row holds is
set to its declared value at the next input, as a SET_GLOBAL of that value would set it: its
revision moves in that input, the decision's revisions name it, and each job whose condition
reads it gets one attempt. A name with a row keeps it, a deleted name continues from its
tombstone's revision, a name both estates declare is never set, and a declaration the update
removes changes no row. The live application selects the names; a replay reads them from the
record, and a snapshot taken between the swap and the next input carries them.

These scenarios run at the oracle. The engine's own are in `test_update_seeds_global_engine.py`.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from dsl41.canon import canonical_bytes, decode
from dsl41.ir import lower_source
from dsl41.oracle import Oracle, update_seeds, update_wakes
from dsl41.oracle_state import CarriedRows, Event
from dsl41.reload_diff import diff
from dsl41.reload_update import seeded_globals, woken_members
from dsl41.runner_journal import oracle_rows

T = datetime(2026, 7, 1, 9, 0)

#: the cause of a reader's attempt when the update applied configuration rev 2
CAUSE = "configuration rev 2 set H (DL-579)"


def _at(seconds: int) -> datetime:
    return T + timedelta(seconds=seconds)


def _cmd(name: str, extra: str = "") -> str:
    return f"insert_job: {name}\njob_type: c\ncommand: x\nmachine: m1\n{extra}\n"


def _global(name: str, value: str) -> str:
    return f"insert_global: {name}\nvalue: {value}\n\n"


def _set(name: str, value: str, seconds: int) -> Event:
    return Event(at=_at(seconds), kind="SET_GLOBAL", payload={"name": name, "value": value})


#: the live estate: `Y` alone, no global
OLD = _cmd("Y")
#: `J` waits for `v(H) = go`
READER = _cmd("J", "condition: v(H) = go\n")


def _update(oracle: Oracle, text: str, rev: int = 2) -> tuple[str, ...]:
    """Apply `text` as an update does: select the members it wakes and the globals it seeds,
    then swap. Answer the globals."""
    new = lower_source(text)
    changed = [change.name for change in diff(oracle.catalog, new, {}, {}).changed]
    woken = woken_members(oracle.catalog, new, changed)
    seeded = seeded_globals(oracle, new)
    oracle.replace_catalog(
        new,
        semantics=oracle.semantics,
        tz_aliases=None,
        default_tz=None,
        woken=update_wakes(woken, rev),
        seeded=update_seeds(seeded, new, rev),
    )
    return seeded


def _global_row(oracle: Oracle, name: str) -> tuple[str | None, int]:
    return oracle.store.global_value(name), oracle.store.revision(f"global:{name}")


def _row(oracle: Oracle, job: str) -> tuple[str, int]:
    row = oracle.store.job[job]
    return row.status, row.run_number


def test_sem08_an_update_that_declares_a_global_sets_it_and_starts_its_reader() -> None:
    """Nothing moves between the inputs. The next input sets `H` at revision 1, names it in its
    revisions, and starts `J` with the update's cause."""
    oracle = Oracle(lower_source(OLD))
    oracle.advance(_at(0))
    assert _update(oracle, OLD + _global("H", "go") + READER) == ("H",)
    assert _global_row(oracle, "H") == (None, 0)
    with oracle.batch(_at(1)) as batch:
        pass
    assert batch.revisions["global:H"] == 1
    assert _global_row(oracle, "H") == ("go", 1)
    assert _row(oracle, "J") == ("RUNNING", 1)
    assert oracle.store.job["J"].started_by == CAUSE
    starts = [e for e in oracle.trace() if e.job == "J" and e.transition == "INACTIVE->STARTING"]
    assert [e.cause for e in starts] == [CAUSE]
    assert oracle._seeded == {}


def test_sem08_a_seeded_value_that_does_not_satisfy_the_reader_waits_for_a_set_global() -> None:
    oracle = Oracle(lower_source(OLD))
    _update(oracle, OLD + _global("H", "no") + READER)
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("no", 1) and _row(oracle, "J") == ("INACTIVE", 0)
    oracle.feed(_set("H", "go", 2))
    assert _global_row(oracle, "H") == ("go", 2) and _row(oracle, "J") == ("RUNNING", 1)
    assert oracle.store.job["J"].started_by == "SET_GLOBAL H"


def test_sem08_a_global_a_set_global_gave_a_row_first_keeps_its_row() -> None:
    """Rule 3: the operator set `H` before the estate declared it. The update selects nothing,
    and the next input moves neither the value nor the revision."""
    oracle = Oracle(lower_source(OLD))
    oracle.feed(_set("H", "mine", 0))
    assert _update(oracle, OLD + _global("H", "go") + READER) == ()
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("mine", 1) and _row(oracle, "J") == ("INACTIVE", 0)


def test_sem08_a_deleted_global_is_seeded_and_continues_from_its_tombstone() -> None:
    """Rule 3: a tombstone is no row. The seed takes the tombstone's revision plus one at the
    input's commit, so a revision read before the delete does not match after it."""
    oracle = Oracle(lower_source(OLD))
    oracle.feed(_set("H", "a", 0))
    oracle.feed(_set("H", "b", 0))
    oracle.feed(_set("H", "DELETE", 0))
    assert oracle.store.global_tombstones == {"H": 2}
    assert _update(oracle, OLD + _global("H", "go") + READER) == ("H",)
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("go", 3) and oracle.store.global_tombstones == {}
    assert _row(oracle, "J") == ("RUNNING", 1)


@pytest.mark.parametrize("deleted", [False, True], ids=["value-changed", "deleted"])
def test_sem08_a_global_both_estates_declare_is_never_seeded(deleted: bool) -> None:
    """Rule 4: the update changes `H`'s declared value. Its row keeps the genesis value, or a
    delete keeps it absent."""
    old = OLD + _global("H", "a") + READER
    oracle = Oracle(lower_source(old))
    if deleted:
        oracle.feed(_set("H", "DELETE", 0))
    assert _update(oracle, old.replace("value: a", "value: go")) == ()
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ((None, 0) if deleted else ("a", 1))
    assert _row(oracle, "J") == ("INACTIVE", 0)


def test_sem08_a_declaration_the_update_removes_changes_no_row() -> None:
    oracle = Oracle(lower_source(OLD + _global("H", "a")))
    oracle.feed(_set("H", "b", 0))
    assert _update(oracle, OLD) == ()
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("b", 2)


def test_sem08_a_later_swap_before_the_input_keeps_the_owed_seed() -> None:
    """Two swaps with no input between: the second drops `H`'s declaration, which changes no
    global, so the first update's seed is still made at the next input."""
    oracle = Oracle(lower_source(OLD))
    assert _update(oracle, OLD + _global("H", "go")) == ("H",)
    assert _update(oracle, OLD, rev=3) == ()
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("go", 1)


def test_sem08_a_snapshot_between_the_swap_and_the_next_input_carries_the_seed_once() -> None:
    """The carried rows hold the owed seed with its value and its configuration rev; the
    restored oracle sets the global at its first input and owes nothing after. Rows that owe
    none have no key."""
    oracle = Oracle(lower_source(OLD))
    assert "seeded" not in oracle_rows(oracle)
    new = OLD + _global("H", "go") + READER
    _update(oracle, new)
    dumped = oracle_rows(oracle)
    assert dumped["seeded"] == {"H": ["go", 2]} and dumped["wake_owed"]
    carried = CarriedRows.model_validate(decode(canonical_bytes(dumped)))
    restored = Oracle(lower_source(new), carried=carried)
    restored.advance(_at(1))
    oracle.advance(_at(1))
    assert _global_row(restored, "H") == _global_row(oracle, "H") == ("go", 1)
    assert _row(restored, "J") == _row(oracle, "J") == ("RUNNING", 1)
    assert restored._seeded == {} and "seeded" not in oracle_rows(restored)
    assert canonical_bytes(oracle_rows(restored)) == canonical_bytes(oracle_rows(oracle))


def test_sem08_a_job_that_reads_two_seeded_globals_is_looked_at_once() -> None:
    """One application looks at a reader once. `J` is ON_NOEXEC and reads both seeds: it
    bypasses to SUCCESS once, at run 1, with a cause that names both globals."""
    reader = _cmd("J", "status: ON_NOEXEC\ncondition: v(A) = go & v(B) = go\n")
    oracle = Oracle(lower_source(OLD))
    assert _update(oracle, OLD + _global("A", "go") + _global("B", "go") + reader) == ("A", "B")
    oracle.advance(_at(1))
    assert _row(oracle, "J") == ("SUCCESS", 1)
    cause = "configuration rev 2 set A, B (DL-579)"
    assert oracle.store.job["J"].started_by == f"ON_NOEXEC bypass ({cause})"
    moves = [e for e in oracle.trace() if e.job == "J" and e.transition.endswith("SUCCESS")]
    assert len(moves) == 1 and cause in moves[0].cause


def test_sem08_a_member_the_update_wakes_and_that_reads_the_seed_is_looked_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`M`, ON_NOEXEC, waits in the running box `P` on `s(Q)`, and `R` keeps `P` running. The
    update makes `M` wait on `v(H) = go` and declares `H`. DL-564's attempt bypasses `M` once,
    at run 1, with its own cause. The reader's look adds no attempt: the oracle makes exactly
    one root attempt for `M` in that input."""
    old = (
        "insert_job: P\njob_type: b\n\n"
        + _cmd("M", "box_name: P\nstatus: ON_NOEXEC\ncondition: s(Q)\n")
        + _cmd("R", "box_name: P\n")
        + _cmd("Q")
    )
    new = old.replace("condition: s(Q)", "condition: v(H) = go") + _global("H", "go")
    oracle = Oracle(lower_source(old))
    oracle.feed(Event(at=_at(0), kind="STARTJOB", payload={"job": "P"}))
    assert _row(oracle, "M") == ("INACTIVE", 0) and _row(oracle, "P") == ("RUNNING", 1)
    assert _update(oracle, new) == ("H",)
    real = oracle._attempt_root
    attempts: list[tuple[str, str]] = []

    def counted(job: str, relay: str, cause: str, *, source: str | None = None) -> None:
        attempts.append((job, cause))
        real(job, relay, cause, source=source)

    monkeypatch.setattr(oracle, "_attempt_root", counted)
    oracle.advance(_at(1))
    cause = "configuration rev 2 changed the condition (DL-564)"
    assert [a for a in attempts if a[0] == "M"] == [("M", cause)]
    assert _row(oracle, "M") == ("SUCCESS", 1)
    assert oracle.store.job["M"].started_by == f"ON_NOEXEC bypass ({cause})"
    moves = [e for e in oracle.trace() if e.job == "M" and e.transition.endswith("SUCCESS")]
    assert len(moves) == 1 and cause in moves[0].cause


def test_sem08_a_declared_delete_is_stored_as_text_and_a_later_delete_removes_it() -> None:
    """The seed stores the declared value as written: `value: DELETE` is the text DELETE, where
    `SET_GLOBAL H=DELETE` deletes. A later SET_GLOBAL of DELETE removes the row and keeps its
    revision in a tombstone."""
    oracle = Oracle(lower_source(OLD))
    assert _update(oracle, OLD + _global("H", "DELETE")) == ("H",)
    oracle.advance(_at(1))
    assert _global_row(oracle, "H") == ("DELETE", 1)
    oracle.feed(_set("H", "DELETE", 2))
    assert _global_row(oracle, "H") == (None, 0) and oracle.store.global_tombstones == {"H": 1}
