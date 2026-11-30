# Attempts and the engine stop

## Purpose

An attempt is one launch of a run's command.
The attempt tier follows each attempt from its dispatch to its outcome and stops it on request.
The engine tier stops the engine: it stops every unsettled attempt, waits for them up to a deadline, and records how the engine ended.
The engine runs both: every command attempt, every drain and a restart's catch-up of the attempts it finds open go through them ([DL-424](../decision-log.md), DL-433).

## Fate

The tiers hold no storage, so they need none of the storage capabilities.
The wiring journals each outcome and its follow-up plan in one transaction, which needs an atomic multi-record commit.

## Interface

- `AttemptTier(processes, machines=...)` keeps one attempt instance per attempt on the engine's executor, keyed by the attempt's run id.
- Its observations: `dispatch(run_id)` before anything spawns, `spawn_recorded`, `status_recorded`, `spawn_failed`, `wrapper_exited`, `stop`, `stop_all`, and `forget` for an ended attempt; a restart's `engine_died`.
- `Processes` is what the attempt tier asks of the world: `stop` (ask the wrapper), `end_lost` (a wrapper that exited with no record) and `record_outcome`.
- `EngineTier(effects, attempts)` keeps the one lifecycle instance. Its events: `replay_done`, `stop_requested`, `abort_deadline`; it posts `all_attempts_settled` itself.
- `EngineEffects` journals the drain and the shutdown records, cancels the file watchers, arms the deadline and exits the process.
- `exit_record_from_status` turns one readable `status.json` into the chart's exit record. The spool reader (`runner_adapters.read_spool_record`) has decoded it; the names of the time fields it dropped become the record's `dropped` (DL-582).
- `oracle_input_for` says what an outcome feeds the oracle, through the adapter's own `outcome_from_status`.
- `follow_up_plan` is the interruption rule: the plan committed with an outcome, as ordered steps.
- An attempt's identity is the uuid4 `run_id` its `dispatch` record binds ([DL-118](../decision-log.md)). Its ordinal `n` names its spool, `runs/<job>.<run>/<n>/`, its display `<job>.<run>.<n>` and its `DSL41_ATTEMPT`; the run's log files stay one level up. A file watch's attempt one keeps the run's directory itself; a later one has `runs/<job>.<run>/<n>/` (DL-566).
- The engine is both protocols (`runner_stops.EngineStops`). `LocalCommandAdapter.observe` reports the wrapper's spool to the attempt tier, and the attempt's `Launch` carries its stops to the wrapper (DL-576).
- `dsl41 engine stop` (the socket's `engine_stop`, adm tier) and SIGTERM post `stop_requested` as a step of the engine's single writer.

## States

One attempt's states are [attempt](../state-machines.md#attempt): SPAWNING, RUNNING, STOPPING and ENDED, with the outcome as ENDED's data.
The engine's states are [engine_lifecycle](../state-machines.md#engine_lifecycle): STARTING, RUNNING, DRAINING and STOPPED.
Each anchor holds the generated diagram and transition table.
The [chart lifecycles](../chart-lifecycles.md) view lists each target state with the ways into it.

## Invariants

- A running attempt is stopped only through its wrapper ([DL-576](../decision-log.md)). The engine sends no signal to a command and reads no `/proc` for a running attempt. A stop returns at once.
- Before the whole spec line reached the kernel, a stop kills the wrapper, since it has launched nothing ([DL-359](../decision-log.md)). The adapter reads that from the transport: a byte of the line still in its buffer means the newline has not reached the wrapper. Once the line is in the pipe the wrapper may launch, so it is never killed: the reading latches, and a line queued after the spec does not undo it (DL-575, DL-576).
- After that, a KILLJOB of any origin, `term_run_time` and terminators included, writes one `kill` line with its list and leaves the pipe open: `kill_signals`, default INT then KILL, five seconds apart, or the command's own override (DL-462). Every other stop closes the pipe, the wrapper's stdin: an update's, the engine's drain, a terminal CHANGE_STATUS and the stop before a later run's start. The wrapper then starts no command, or runs its stop sequence on the command's group, and records it. A line that cannot be written is one line in the engine's log, and the pipe is closed. An admitted SEND_SIGNAL writes one `signal` line to its job's RUNNING attempt and stops nothing; its admission reads the launch's record of whether the command was composed with `exec`, never the current setting or catalog (DL-586).
- The engine waits for the wrapper's exit and nothing else: no ladder, no timer, no survivor check. An attempt in STOPPING ends at its record, or at the wrapper's exit with none. A command that survives its KILL keeps its wrapper, and so its attempt, in STOPPING; `status` shows it with the time its stop began.
- A stop's outcome is the first cause the engine recorded, whatever cause the wrapper's record carries; the command's own end is in `observed`. An exit is natural only when its record is seen before the stop. An oracle kill has cause `oracle_kill` and plan `none`, whatever the row says when the record lands.
- A second stop of a STOPPING attempt is ignored and keeps the first cause. A `spawn.json` seen in STOPPING keeps the pid and starts nothing.
- A mutation admitted after `stop_requested` is rejected with `engine_draining`, its time half applied; queries, `subscribe` and `engine_stop` stay legal. While draining, a start the oracle decides is journaled `dispatch_pending` for the restart. The drain's deadline is the longest stop sequence, `grace_term_s` for a closed pipe or `5(n-1)` seconds for a KILLJOB list of `n` already under way, plus `grace_kill_s` and five seconds.
- Nothing is looked for after an attempt ended. A helper the command leaves behind lives on with no warning until the next engine start ends it, and the job's next run is not kept back by it.
- A wrapper that exits with no record and that the engine did not kill is lost. On Linux the processes carrying its attempt's cookie, `DSL41_COOKIE=<root_id>.<run id>`, are read twice, 50 ms apart, and each is KILLed; off Linux nothing is looked for. The attempt is `unobservable` with its stop's cause, else `wrapper_lost`, and the interruption rule applies.
- A job's next dispatch waits while any attempt of the job is unsettled. An attempt settles once its wrapper exited, its record was read and its plan is done. A start the oracle decides meanwhile is journaled `dispatch_pending` and launched when that attempt settles. `status` shows the attempt that keeps it back beside the job, with the time its stop began ([DL-426](../decision-log.md)).
- A start of a job whose earlier run is still live, after an injected INACTIVE ([DL-235](../decision-log.md)), first stops that run's attempt as an oracle kill, its pipe closed, then waits for it to settle like any other start. No path stops one attempt and launches another in the same step.
- `engine_died` is a restart's only. It ends an attempt with no record from SPAWNING, RUNNING or STOPPING as `unobservable`, with the cause of the stop it took first, else `engine_death`.
- An attempt is settled only once it ended and the wiring calls `plan_done` for its follow-up plan. The engine tier posts `all_attempts_settled` only in DRAINING, when no attempt is unsettled.
- An interrupted attempt of an idempotent job reruns the same run under the next ordinal, with a run id the plan names before it can run and the same `DSL41_JOB`, `DSL41_RUN_NUMBER` and `DSL41_SCHEDULED_AT`. While the engine drains, the rerun waits for the restart. One of a job named in `non-idempotent.toml` is one oracle transition: a FAILURE with cause `interrupted` that holds the job before its own start or a dependent's is evaluated, with the evidence. A removed job, or a run the oracle ended, gets nothing ([DL-424](../decision-log.md)).
- An interrupted attempt numbered at least `MAX_ATTEMPTS_PER_RUN + n_retrys`, 5 plus the applied CMD retry count, is held like a marked job's; its evidence names that limit. A run never exceeds 25 attempts (DL-485). A file watch an update changed since its attempt's `dispatch` takes this rule where it is taken up, after the application or at a restart: it ends `stopped` with cause `update_stop`, and its plan is a command's the update stopped, `rerun`, `hold` at the limit, or `none` (DL-566). A watch cannot be named in `non-idempotent.toml` (lint L025), so a marked job's hold never reaches one.

## Failure and recovery

- A command that ignores TERM gets KILL from its wrapper after `grace_term_s`; a KILLJOB's list ends with KILL.
- A drain that does not settle by the deadline ends `unclean_shutdown` with the unsettled attempts named, and the engine exits 0.
- A second stop request moves the deadline to now.
- A stop request during the replay journals `shutdown_during_startup` and exits 0.
- A crash while draining is found at the restart from the replayed lifecycle, which journals `drain_interrupted`; every attempt the `draining` record names keeps its stop, posted before any record, so an exit the drain caused stays `stopped`.
- Only the lifecycle's STOPPED writes a shutdown record, before the snapshot that covers it; a crash, or a failed write, exits 1 and leaves the record out.
- An engine death ends every running attempt: the pipe closes, and each wrapper runs its closed-pipe sequence and records `parent lost`; a wrapper already in a KILLJOB's sequence keeps it and records `kill requested`. The restart waits for no wrapper (DL-433). Every open attempt has its instance in SPAWNING before the loop's first step. Then the start-up function ends what the engine that died left, before the engine serves (DL-580): on Linux two scans 50 ms apart find every process carrying the run root's cookie; each gets TERM; the grace polls every 50 ms, a sleep never longer than what is left of `grace_term_s`, ends early when two polls in a row find nothing, and at its end KILL goes to the union of its last two polls. One log line names the pids each signal was sent to. It asks nothing about attempts: an open attempt's command, a helper an ended attempt left and a process of an attempt the store does not know are ended alike. A wrapper carries no cookie and is never signalled. Off Linux nothing is done.
- Each attempt without an outcome is observed once, as a step of the loop, before any time advance: its spool read once, `spawn_recorded`, the recorded first stop, then its record or `engine_died`. A wrapper found alive is not awaited, and a record it writes later cannot revise the journal's outcome or the follow-up; offline history can still read its end time (DL-580).
- A restart quarantines an attempt whose records cannot be trusted (a spool that cannot be listed, a status the spool reader refuses, or a refused `spawn.json` with no status; refused means another attempt's, an unsupported version, one that does not decode, or a defined field that is not sound). A readable status decides beside a refused `spawn.json`, whose start time and pid are then unknown. A quarantine is: one `unobservable` outcome with cause `quarantined`, the reason, the command pid a readable `spawn.json` names and the pids the start-up function found carrying its cookie as its note; the hold forced wherever the interruption rule would rerun or hold, `none` where the oracle ended the run or the job left the catalog.
- Stated limit: a process that leaves the command's group gets no stop signal until the next engine start. A command stuck in the kernel past its KILL holds its attempt in STOPPING. A restart inside a wrapper's grace finds no status yet and ends the attempt with the engine; the follow-up is the same. Two engines started from copies of one run root on one host end each other's commands. The unit's cgroup is the stronger fence under systemd.
- A gap in either chart is a statechart error, and the engine exits 7 ([statechart-engine §5](../statechart-engine.md#5-the-step-and-the-worklist)).

## Owning modules

- `src/dsl41/runner_attempts.py`: both tiers, the translation, the oracle mapping and the plans.
- `src/dsl41/runner_stops.py`: the engine's side of the tiers: a stop asked of the wrapper, a lost wrapper's command, the start-up function and the drain's deadline.
- `src/dsl41/runner.py`, `src/dsl41/runner_startup.py`: the plans carried out, the drain, and the restart's fold, start-up function call and catch-up.
- `src/dsl41/engine_charts.py`: the two charts and their records.

## Tests

- `test_a_status_record_translates_to_its_exit_record_and_outcome`
- `test_each_outcome_feeds_the_oracle_what_the_adapter_maps`
- `test_an_interrupted_idempotent_job_reruns_the_same_run_under_the_next_attempt_id`
- `test_an_interrupted_marked_job_is_failure_interrupted_then_held_with_its_evidence`
- `test_a_run_the_oracle_ended_or_a_later_run_gets_no_follow_up`
- `test_a_drain_with_twenty_attempts_asks_every_wrapper_at_once_and_waits_for_none`
- `test_a_spawn_record_while_stopping_keeps_the_pid_and_asks_nothing_more`
- `test_a_wrapper_that_exits_with_no_record_has_its_command_ended_and_is_unobservable`
- `test_a_second_stop_request_moves_the_deadline_to_now`
- `test_the_tiers_alone_reach_every_coverage_item_of_both_charts_but_one`
- `test_a_stop_writes_a_kill_line_only_once_the_spec_reached_the_kernel`
- `test_spec_sent_latches_once_the_line_reached_the_kernel`
- `test_a_drain_stops_every_attempt_and_records_a_clean_shutdown`
- `test_a_command_that_ignores_term_is_killed_after_the_grace`
- `test_a_second_stop_moves_the_deadline_to_now_and_the_restart_reruns`
- `test_a_crash_while_draining_is_reported_at_the_restart`
- `test_a_mutation_is_admitted_wholly_before_the_stop_or_refused_after_it`
- `test_an_attempt_and_its_replacement_keep_one_identity_through_the_store`
- `test_a_stop_waits_for_the_wrapper_and_a_spawn_record_after_it_starts_nothing`
- `test_an_attempt_whose_wrapper_does_not_exit_stays_stopping_and_holds_the_drain`
- `test_a_new_run_waits_for_the_stop_of_the_run_before`
- `test_a_restart_after_an_injected_inactive_waits_for_the_earlier_run_s_stop`
- `test_a_stop_before_the_spawn_is_observed_keeps_the_next_run_back`
- `test_a_killjob_before_spawn_json_writes_its_kill_line_to_the_wrapper`
- `test_a_lost_wrapper_s_command_is_found_by_its_marker_twice_and_killed`
- `test_a_wrapper_killed_mid_run_has_its_command_ended_and_the_attempt_reruns`
- `test_a_command_that_outlived_its_wrapper_is_stopped_at_the_restart`
- `test_an_engine_killed_with_commands_running_has_them_ended_at_the_next_start`
- `test_a_wrapper_in_its_sequence_at_the_restart_is_not_signalled`
- `test_the_start_up_function_asks_nothing_about_attempts`
- `test_exit_0_with_a_damaged_end_is_a_success_at_a_restart`
- `test_a_status_that_does_not_read_is_quarantined_at_a_restart`
- `test_live_a_status_that_does_not_read_is_read_as_no_record`
- `test_a_spawn_that_does_not_read_beside_a_readable_success_is_a_success_at_a_restart`
- `test_an_interruption_with_a_damaged_end_has_an_unknown_end_at_a_restart`

## Open findings

The [risk map](../risk-map.md) has no row for this block yet.

## Gaps found

- A wrapper stuck before its command starts (a hung mount at the job's files) holds its attempt in STOPPING until the mount recovers; a drain then ends at its deadline with an unclean shutdown, and the engine exits after its teardown. This is a stated limit (DL-576).
- Off Linux a lost wrapper's command is not looked for: under the systemd unit the cgroup ends it at the next stop, otherwise it runs to completion, and the attempt ends `unobservable`. This is a stated limit ([DL-426](../decision-log.md), DL-576).
