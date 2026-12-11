# Scheduler and timer frontier

## Purpose

For maintainers tracing a scheduled start. The job owns its settled boundary
and pending occurrence. The engine supplies time observations and delivers due
work in order (DL-591).

## Fate

A committed pending occurrence survives snapshot and replay. A valid exhausted
calendar leaves its job dormant. `leader.lock` fences the single writer (DL-424).
The v29 frontier and decided set are read when the start converts a v29 root
(DL-601). V30 stores job boundaries
and the durable admission position.

## Interface

- `JobTimer` reads a detached `TimerSpec` and returns the next instant or a count
  with its first and last slot (DL-590).
- The engine selects a queued input, an oracle timer, a clock sleeper, or an
  eligible committed occurrence. Equal schedule due instants sort by job name.
- Startup captures the RESUME logical stamp, ordinary admission bound and
  downtime floor. Rehearsal uses the same writer with a virtual clock.
- `timers`, `status`, and `explain` read committed pending occurrences.

## States

See the generated [job lifecycle](../job-chart-lifecycle.md). The schedule is a
separate part of the carried job state.

## Invariants

- One current pending occurrence per idle eligible job. A busy job settles its
  slots when it leaves the busy period. A fault suspends future schedule work.
- Selection consumes nothing. Native admission and replay match the same durable
  identity. The original due instant can differ from admission time.
- A live stall and downtime have separate accounting. The committed RESUME floor
  settles downtime and the same restart cannot count it twice.
- A native edit settles through the swap instant under the old recurrence. A
  replacement recurrence starts strictly after the swap.

## Failure and recovery

The engine restores stored tokens and bounds without calendar lookahead. An
accepted scheduling rule's typed fault belongs to the job (DL-592). Unknown
failures with uncertain state abort with their original cause.

## Owning modules

- `job_timer.py` and `autocal.py` compute recurrence.
- `job_schedule.py`, `oracle.py`, `oracle_state.py`, and `oracle_writers.py` own
  job schedule state and decisions.
- `runner.py`, `runner_startup.py`, and `runner_journal.py` own delivery, recorded
  clock observations and durable storage.

## Tests

`test_job_timer.py` checks recurrence. `test_job_schedule_checkpoint.py` checks
admission and replay. `test_job_schedule_edits.py` checks edits and waiting
members. `test_schedule_recovery.py` checks fault and restart behavior.
`test_hypothesis_feed_only_vs_advance_interleaved_traces_identical` checks the
ordering of the separate oracle deadline timers.

## Open findings

See the row "Scheduler and timer frontier" in [the risk map](../risk-map.md).
The row lists no open finding. `runner_clock.py` and `autocal.py` are in the 100% gate ([DL-298](../risk-map.md#closed-by-dl-289dl-306)).

## Gaps found

None.
