# State-29 run roots

For maintainers who change the engine's start or its stored state. This folder holds two
run roots written by commit `61f30a8`, the last commit whose engine writes state 29. The
tests start this release on copies of them (DL-601). No test imports or runs code of
that commit.

## What each root holds

Each root is the folder `run` beside its estate. Its `engine.db` is stored as
`engine.sql`, an SQL dump; the other files are as the engine left them. Git keeps no
empty folder, so the test helper creates `runs/` and `plans/` where they are missing.

- `virtual/`: a main-config estate (`estate/`) and its root, written on a virtual clock
  from 2026-07-01 08:00 UTC and stopped cleanly at 08:20.
  - `tick_a` starts at 08:20, the stop's instant, and completes; `tick_b` starts daily at
    08:40.
  - `w` is a file watch scheduled at 08:15. An update changed it while the engine drained,
    so a `config applied` that names it follows its dispatch, and its attempt is open.
  - `v` is a file watch started by hand, open at the stop.
  - `m` is a manual command, put on hold and taken off hold while idle.
  - `j` and `k` are manual commands stopped by the update and by the drain; each has a
    plan to run again.
  - Five requests carry ids: `hold-m`, `release-m`, `force-v`, `force-j`, `force-k`.
  - The journal is not pruned: seq 1 is retained.
- `real/`: a one-job JIL file (`estate.jil`) and its root, started by that commit's
  `dsl41 run estate.jil --run-root run --as-machine fixture-host` on the real clock and
  stopped by SIGTERM once it ran.

Each root records the host name `fixture-host`. Spool paths are relative to the root's
parent folder, so a test runs from that folder.

## Write them again

`write_fixture.py` wrote both roots. It runs in a checkout of `61f30a8` with that
checkout's own environment:

```sh
git worktree add --detach /tmp/dsl41-61f30a8 61f30a8
cd /tmp/dsl41-61f30a8
uv sync --frozen --extra dev
mkdir /tmp/dsl41-state29
uv run python <this repo>/tests/fixtures/state29/write_fixture.py /tmp/dsl41-state29
```

Then replace `virtual/` and `real/` here with the two folders it wrote. Ids, hashes,
process ids and the real root's times differ on each write; the rest is the same.
