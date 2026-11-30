# Capacity waiter and reservation

## Purpose

This block models AutoSys machine load and virtual resources on one host ([runner-design §1](../runner-design.md#1-mission-and-scope)).
It decides whether a start may take its units now, queues it in QUE_WAIT if not, and readmits waiters in a fixed order.
It records which run holds which units, which units a job keeps after its run, and which units a depletable resource has spent.
No contract section is dedicated to it; the sources are cited below.

## Fate

The code and its contract carry over unchanged if the storage under the runner changes.
It needs none of the storage capabilities.
Reason: `CapacityPool` in `src/dsl41/capacity.py` holds no state. It is a pure function of the catalog, the rows and `consumed` ([DL-120](../decision-log.md)).
Reservations and waiter ranks ride on the job rows in `RuntimeState`; snapshots carry them with the rows ([runner-design §7](../runner-design.md#7-journal-and-recovery-e1-prod-grade), [DL-428](../decision-log.md)).

## Interface

- `CapacityPool(catalog, semantics)`: `demand_vector`, `used`, `can_admit`, `load_blocked`, `resource_blocked`, `has_priority_waiters`, `sorted_waiters`, `keeps_held`.
- Helpers in `capacity.py`: `checks_load`, `job_priority`, `release_policy`, `to_reservations`.
- Row fields: `JobRuntime.reservations`, a tuple of `CapacityReservation`, and `JobRuntime.waiter_seq`. Owner fields: `RuntimeState.consumed` and `enqueue_counter`.
- Owner verbs: `reserve`, `take_over_held`, `release_reservations`, `release_held`, `enqueue_waiter`, `dequeue_waiter`.
- Oracle steps: `_admissible` and the start's facts (`oracle_facts.StartFacts`), the admitted start's extent (`OracleCascade._extent`, `_frees_excess`), the queue's scan (the `queue_scan` chart's guards and actions in `scan_chart.py`, `ScanFacts`, `ReadmitFacts`), the period opening's release (`Oracle._release_removed_holders`), and the writers `_w_reserve`, `_w_take_over`, `_w_on_held`, `_w_queue`, `_w_readmit`, `_w_released`, `_w_release_ignored` and `_w_opening`.
- Operator verb: RELEASE_RESOURCE ([control-protocol §3](../control-protocol.md#3-mutating-verb-sendevent)).
- Semantic switches: `renewable-free` and `queued-recheck` ([runner-design §8a](../runner-design.md#8a-semantic-switches)).

## States

Two regions of the [job](../state-machines.md#job) chart hold this block's states:

- `holding`: one job's units, reserved, held or none, and what a run's end does to them.
- `status`: the QUE_WAIT rows, where a waiter enters and leaves the queue.

The [queue_scan](../state-machines.md#queue_scan) chart runs the queue's scan: its passes, each waiter's turn and a request made inside a pass.

The anchor holds the generated diagram and row table.
A threshold request is checked at admission and never reserved.

## Invariants

- An ordinary admission takes the whole demand vector or nothing ([DL-50](../decision-log.md)).
- Two exceptions come from [DL-256](../decision-log.md): a forced start of a FAILURE or TERMINATED holder runs on its held units plus its machine load, and a queued holder keeps its held units while it waits.
- Only a positive priority checks machine load, and every start holds its load ([DL-247](../decision-log.md)).
- A load waiter blocks lower priorities on its machine ([DL-247](../decision-log.md)). A resource waiter that passed its load check blocks lower priorities that name its resources ([DL-255](../decision-log.md)).
- Waiters readmit in a total order read off the rows ([DL-50](../decision-log.md), [DL-247](../decision-log.md)).
- The row-level capacity rules are in period-model §5 (`period-model.md`, retired in 2.0.0). `RuntimeState._check_capacity` checks the row invariants when each input commits; the verbs, such as `reserve` and `take_over_held`, enforce the rest.
- Usage is spent units plus units on rows; nothing stores the sum ([DL-120](../decision-log.md)).
- A renewable's unfreed units stay held by the job; a depletable's are spent ([DL-256](../decision-log.md)).
- What a job re-checks as it leaves the queue is a switch ([DL-257](../decision-log.md)).
- A holder's units are released before its referencers wake ([DL-50](../decision-log.md), amendment 1). A box that restarts on its own completion starts the member again before that release: the start settles the run that ended first, by the policy of its end, and then reserves or queues like any start (DL-340).
- QUE_WAIT belongs to this block; an operator never injects it ([DL-264](../decision-log.md)).
- How the dossier reads `job_load`, `priority` and `resources`: [autosys-semantics §5](../autosys-semantics.md#5-attributes-with-control-flow-teeth-quick-inventory).

## Failure and recovery

- The oracle sizes only buckets it can read. Preflight refuses an unsized resource, an unknown `res_type`, `FREE=Y` or `FREE=A` on a depletable ([DL-287](../decision-log.md)) and a demand that can never fit ([runner-design §8](../runner-design.md#8-preflight--refuse-loudly-run-honestly), [DL-50](../decision-log.md), [DL-247](../decision-log.md)).
- KILLJOB on a queued job dequeues and terminates it. ON_ICE dequeues it to INACTIVE ([DL-50](../decision-log.md)).
- A waiter that can never fit at runtime, such as one on a spent depletable, blocks lower priorities that name that resource. Preflight cannot see it ([DL-255](../decision-log.md)).
- Snapshots carry held units on their rows. A carried holder absent from the catalog gives its units back at the first input (`Oracle._release_removed_holders`; [DL-256](../decision-log.md)).
- Recovery restores the snapshot and replays the retained inputs ([runner-design §7](../runner-design.md#7-journal-and-recovery-e1-prod-grade), [DL-428](../decision-log.md)).
- A snapshot's ranks are checked when it is read and when it is written (`oracle_state.check_carried_rows`, DL-585). A rank is held exactly by a QUE_WAIT row of the snapshot's jobs table; a tombstone keeps a removed waiter's QUE_WAIT and no rank. Ranks are positive, distinct and at most `enqueue_counter`; timer tokens likewise against `timer_seq`, checked apart. `enqueue_counter`, `timer_seq` and `consumed` are integers, not booleans and not negative. A restart refuses a snapshot that breaks one, exit 2, naming the field; the engine does not write one.

## Owning modules

- `src/dsl41/capacity.py`: buckets, demand, blocking, queue order.
- `src/dsl41/oracle.py`: admission, release, readmission, RELEASE_RESOURCE.
- `src/dsl41/oracle_state.py`: `CapacityReservation`, the row fields, the verbs and the commit-time check.

## Tests

- `test_dl50_admission_never_overcommits_and_is_deadlock_free`
- `test_dl50_mutex_second_requester_queues_then_admits_on_release`
- `test_dl50_depletable_drains_and_never_refills`
- `test_sem10_a_box_restarted_by_its_own_completion_leaves_the_member_its_new_runs_units`
- `test_sem16_a_depletable_is_spent_by_each_run_of_a_self_restarting_member`
- `test_sem16_a_member_the_restart_queues_by_depletion_keeps_its_rank`
- `test_dl50_killing_a_queued_job_removes_it_and_it_never_runs`
- `test_dl247_cheetah_jobc_first_keeps_both_queued_until_jobb_ends`
- `test_dl247_checked_starts_fit_and_respect_priority_blocking`
- `test_dl255_a_waiter_short_on_one_resource_blocks_on_every_resource_it_names`
- `test_dl255_starts_respect_resource_priority_blocking`
- `test_dl256_omitted_free_holds_after_failure_until_release_resource`
- `test_dl256_force_start_of_a_failed_holder_reuses_its_units`
- `test_dl256_held_units_never_overcommit_under_force_and_release`
- `test_dl256_a_circular_wait_over_held_units_breaks_by_an_operator_act`
- `test_dl256_releasing_the_blockers_own_held_unit_leaves_the_circular_wait`
- `test_preflight_resources_refuses_free_y_or_a_on_a_depletable`
- `test_preflight_resources_accepts_free_n_on_a_depletable_and_y_or_a_on_a_renewable`
- `test_dl257_a_queued_job_whose_condition_went_false`
- `test_the_capacity_pool_never_changes_without_a_row_change`

## Open findings

See the row "Capacity waiter and reservation" in [the risk map](../risk-map.md).
Its own finding is [held-unit circular wait](../risk-map.md#held-unit-circular-wait).

## Gaps found

- A circular wait over held units can be built in one catalog with no operator act.
  [DL-286](../decision-log.md) records it as a stated limit, with no static check; the [risk map](../risk-map.md#held-unit-circular-wait) gives the reproduction.
  - DL-256's hold-and-wait composes with DL-255's priority block: a higher-priority holder waits for a unit that a lower-priority holder keeps, and blocks that holder.
  - Only an operator act breaks it: RELEASE_RESOURCE on the job that holds the lacked unit, or KILLJOB on either job and then FORCE_STARTJOB on it.
    RELEASE_RESOURCE on the blocking waiter frees its own units but leaves the wait.
    A forced start of a holder runs on its held units without the unit it lacks (DL-256's reuse rule).
  - `test_dl256_a_circular_wait_over_held_units_breaks_by_an_operator_act` and `test_dl256_releasing_the_blockers_own_held_unit_leaves_the_circular_wait` pin both.
    The DL-50 liveness property covers SUCCESS completions only, and its docstring says so.
- `release_policy` in `capacity.py` applies an explicit `FREE` code to a depletable too, as DL-50 (3) states: with `FREE=A` its units would free when the run completes and never be consumed.
  The vendor documents `FREE` for renewable resources only, and what it does on a depletable is open (Q12, [autosys-semantics §9](../autosys-semantics.md#9-open-questions-and-their-pinned-defaults)).
  Preflight refuses `FREE=Y` and `FREE=A` on a depletable and accepts `FREE=N`, which matches the default ([DL-287](../decision-log.md)).
  An oracle-direct caller is not refused; `test_preflight_resources_refuses_free_y_or_a_on_a_depletable` and its accepting twin pin the gate.
