# TODO

Outstanding work only; history stays in Git. An item stays open until its evidence and independent acceptance are recorded.
A `Next:` line under a blocker or a High item names its first step.

## Blockers (step 0)

None open.

## High

State handled outside a state machine and duplicated logic make the whole system fragile, so they rank here, not under maintenance (owner, 2026-11-10).

- **FEAT-45**: The update's `direct` flag has several owners and the first check after recovery shares an input with a job's stop notice. Give the first check its own input and let `Engine._update_step` alone own the flag (`src/dsl41/runner_update.py`, `src/dsl41/runner.py`). No defect is known.
  Next: write the change against the pinned notice orders in `tests/`.

## Known bugs

### Medium

In fix order. BUG-20 is measured first.

- **BUG-123**: Two synchronous scans can freeze the engine: the start-up scan and a lost wrapper's look open each `/proc/PID/environ` on the event loop, and the kernel makes that open wait while the process is inside the locked stretch of an `exec` (`mm_access` under `exec_update_lock` on current kernels and, by its source, on EL8's 4.18; under `cred_guard_mutex`, held from before the binary is opened, on upstream 4.18). Read from the kernel sources, not reproduced. A process of the engine's uid whose `exec` hangs on storage inside that stretch (the flush of a close-on-exec file with unwritten data on a hung network mount; on upstream 4.18 also the open or the header read of the binary) stops the scan. At a start the engine then never serves. While it runs, a lost wrapper's look stops the loop: the control socket does not answer and nothing is logged, while the jobs run on. `ps -o stat,wchan` shows the engine in `D`; a SIGKILL to the stuck process frees it. A stated limit (DL-580); a fix would take the scan off the loop with a deadline (`src/dsl41/runner_procid.py`, `_read_at`).
- **BUG-128**: The engine reads paths and services it does not own on its one loop: a file watch's check of its pattern, the open of a job's truncate-mode output files, the lookup of a peer's groups for an access-mapped connection and, under `run --ui`, a job's log. A stale hard network mount or a stalled directory service then freezes the engine: no timer fires, no kill is delivered and `status` does not answer. DL-572 logs such a read when it returns, except the log reads under `run --ui` (BUG-127). A fix moves these reads out of the engine's process. Threads in the engine do not serve: the group lookup holds the interpreter lock, and a thread stuck in the kernel keeps the process from exiting. Moving the output open to the wrapper needs a stop rule for an attempt that has not started.
- **BUG-20**: Bounds and per-input scan cost of the live oracle's `_emitted` and `_kill_emissions` histories are unqualified (`src/dsl41/oracle_writers.py:135`, `src/dsl41/oracle.py:361-365`).
- **BUG-118**: A local job may be named like a cross-instance key (`P^PRD`). It then shares one row with the remote job's injected status, so a local run satisfies conditions on the remote job and wakes their readers (`src/dsl41/oracle_reads.py`, the atom reader and the wake index; SEM-07). The vendor's job names do not allow `^`. Decide between refusing the name at lowering and separate keys for remote observations.
- **BUG-119**: The history fold's anchor path builds a job's last run from its row. For a name removed and added back with `status: FAILURE` (DL-561), once retention drops that run's history the run is shown with the seeded status, a result it never had; a re-added INACTIVE row shows a window that starts at the minimum time. A fix must keep a retained earlier run that has no recorded close (`src/dsl41/runner_history.py`, about lines 271-280).
- **BUG-45**: The DST drill runs at 60 times real speed. Above speed 1 it scales the engine's `grace_term_s` and `grace_kill_s` by the speed, so the wait for a wrapper's record after a kill was 5 s real; runs [43324516341](https://github.com/mrbald/dsl41/actions/runs/43324516341) and [41924127515](https://github.com/mrbald/dsl41/actions/runs/41924127515) missed that wait when it was 83 ms real (an `unobservable` kill with the wrapper's record on disk); the engine has no such wait since DL-576. Open: a kill's signal came at +8.8 s ([41817527860](https://github.com/mrbald/dsl41/actions/runs/41817527860)) and +6.8 s ([43195162599](https://github.com/mrbald/dsl41/actions/runs/43195162599)) of engine time, beyond the drill's own `KILL_S` bound of 0.1 s real (6 s at speed 60); their cause is not shown. Also open: three fixed waits stay at 5 engine seconds, about 83 ms real at speed 60: between selected signals, `DRAIN_MARGIN_S` and `SPOOL_EXIT_MARGIN_S`. No run has shown one of them missed. A follow-on start came 17 s of engine time late in run [44715735094](https://github.com/mrbald/dsl41/actions/runs/44715735094), 0.28 s real at speed 60; in run [44762382266](https://github.com/mrbald/dsl41/actions/runs/44762382266) a follow-on start came 46 s late and a kill's signal at +15.9 s, and the rerun passed; in run [46038514348](https://github.com/mrbald/dsl41/actions/runs/46038514348) one came 16 s late, 267 ms real against the 0.25 s `FOLLOW_ON_S`, and the second attempt passed (`examples/dst-drill/drill.py`, `src/dsl41/runner_adapters.py`, `src/dsl41/engine_charts.py`). At a speed above 1 the drill also fakes the monotonic clock, so its `engine.log` carries slow-read and loop-stall WARNING lines that mean nothing (DL-572, DL-574); the verdict does not read them.
- **BUG-3**: `config applied.stopped` reports `none` and `update --wait` misreports a stop-set job that an earlier committed plan reran under its new definition. No unplanned job runs (DL-432). The same list names a job `none` when its command ended by itself just before the admission and its SUCCESS is fed after the application.
- **BUG-8**: A run root started by the legacy unit cannot resume under the main-config unit; no migration path is documented (DL-437).
- **BUG-58**: A reread or update reply can exceed the engine's 16 MiB one-line limit: the reasons in `lint_messages` and `non_idempotent` are unbounded (`src/dsl41/reread_worker.py`). The DL-482 budget covers the definition differences only.

### Low

#### Product

- **BUG-120**: A tick's arm outlives an update that moves the job's time. Shown at the oracle: `X` has `start_times: "09:00"` and `condition: s(Y)`; the 09:00 tick arms `X` behind the false condition; an update moves the time to 18:00; `Y` succeeds at 09:05 and `X` starts then, on the old arm (`src/dsl41/oracle.py`, `replace_catalog`). DL-564 gives a dated member no attempt for this reason.
- **BUG-121**: A member whose date conditions an update removes is not looked at again when its `condition:` did not change. Box `P` runs, `X` waits for its 18:00 tick with a condition that already reads true, an update removes the date conditions: no tick comes, nothing wakes `X`, and `P` stays RUNNING. DL-564 looks only at a member whose condition changed (`src/dsl41/reload_update.py`, `woken_members`).

- **BUG-9**: Restart scans pending sources synchronously on the engine loop (DL-437).
- **BUG-122**: During a drain, `reread` starts its planning process, and a fresh `update` prepares and writes `plans/<token>` before its admission answers `engine_draining`. The handler ends the worker and no job is launched; the cost is one planning pass and its disk writes per request (`src/dsl41/runner_control.py`, the reread and update handlers; found in the review of DL-565).
- **BUG-125**: `reread` forecasts `rerun` for a command an update will stop when that command's attempt is at the attempt limit, and the application then holds the job. The forecast does not read the attempt's ordinal; a file watch's forecast does since DL-566 (`src/dsl41/reread_worker.py`, `preview`). A fix must read the attempt the stop selects, its own run and ordinal, not the job's open attempt.
- **BUG-127**: Under `run --ui` the engine's warnings on its error stream are not shown: the UI library takes over `sys.stderr` for the whole process while the UI runs, and nothing in the UI displays what is written there. This covers every `dsl41: WARNING` line, the slow-read lines of DL-572 included. The service does not run with the UI.
- **BUG-129**: A `reread` or `update` answer's `preview.settings_sources` lists every source path although no setting changed. The engine sends its settings to the preparation worker as JSON, so `kill_signals` arrives as a list while the candidate holds a tuple, and the worker's comparison of the two settings never matches (`src/dsl41/reread_worker.py`, `preview`). The CLI and the terminal UI do not print the field in that case; a raw socket client sees it. Nothing is decided from it.
- **BUG-131**: After a lost connection returns, a terminal UI pane that waited on a settling read can read the estate's files where it should preview the staged read: `_set_connected` follows the pane before the new status is stored, and the stored one was emptied at the disconnect (`src/dsl41/runner_tui.py`, `_set_connected`, `_pane_follow`). That read replaces the staged read, so another operator's `dsl41 update NAME` is answered `stale_plan`. It needs the connection to drop inside one status round trip.
- **BUG-90**: A killed run is taken up again when an operator sets the killed job's row back to RUNNING (`CHANGE_STATUS`) and the engine then dies before the wrapper has written its record. The restart finds no record and no stop cause for the attempt, the outcome is `unobservable` with cause `engine_death`, and an idempotent job reruns under the next ordinal; a job in `non-idempotent.toml` is held, as the rule means. Reproduced through the control socket with the wrapper held before its status write. A wrapper's record that is there says `kill requested`, and the restart reads the kill (DL-576). A kill alone sticks: the row stays TERMINATED and nothing runs again, also when the kill comes before `spawn.json` exists. Whether a drain without an engine death does the same is not shown. The protection the translator means to keep is pinned in `tests/test_runner_attempts.py` (`src/dsl41/engine_charts.py` `outcome_of`, `src/dsl41/runner_attempts.py`). DL-503's case is an ordinary stop, not a kill: an engine stop, an update stop or a teardown that closes the lifeline before `spawn.json` exists, of a command that had already ended, runs that command again at the restart.
- **BUG-91**: Under a base path the web UI's command that saves an image of the screen opens a link the proxy does not serve. That command, in the command palette, delivers a file through the library's download link, which is `<origin>/download/<key>` whatever the base path, so the person gets the proxy's answer for that root path (limit L10 of the web recipe in `docs/deploy.md`, DL-507). Served at the root, it works.
- **BUG-97**: A key with a binding acts after printable keys that arrive within about a millisecond of it. Tab followed in one burst by a space and a letter leaves the console line as typed (`ch x`): the letters land first, Tab then finds nothing to complete and rings the bell. Nothing is sent. Measured in the WebKit lane, whose driver now waits for the completed line before it types on (`src/dsl41/runner_tui.py`, `_ConsoleInput.action_take_suggestion`; DL-519).
- **BUG-32**: The start-up scan, its grace and a lost wrapper's look can miss a process inside an `exec`: the new image has no environment yet, so `environ` reads empty with no error. Each look is two scans 50 ms apart, and the grace ends early only at two empty polls in a row, its KILL going to the union of its last two polls, so a miss is unlikely, not impossible; a process missed at a start lives on (DL-580). A stated limit.
- **BUG-33**: A hook exiting cleanly near its 5 s deadline with a TERM-resistant child is logged as delivery failed. A full-length hook also runs `ps` about 500 times on macOS (PR #315).
- **BUG-39**: `dsl41 lint --timezone-map` treats an empty file as no map, untested (PR #313).
- **BUG-49**: Pilot guidance does not explain the effects of `lint.ignore` and `lint.refuse` (`src/dsl41/lint.py` `rule_known_unsupported`, `src/dsl41/runner_preflight.py:903-915`).
- **BUG-73**: At a restart, a recovered completion whose recorded end falls between two engine clock readings microseconds apart is queued above engine time. A backward step below it during the catch-up then holds it until the wall returns, and `engine started` is recorded first (`src/dsl41/runner.py` `perform_plan`, DL-493).
- **BUG-74**: A snapshot's `enqueue_counter` and `waiter_seq` are installed without range checks at a restart. An inconsistent waiter rank is checked only when an input touches its job (`src/dsl41/oracle_state.py:1299`, `src/dsl41/oracle_state.py:953`).
- **BUG-75**: A plan step's run id read back at a restart is first checked in `dispatch_record`, after `spawn` changed memory. `_check_steps` checks the step count and `DSL41_SCHEDULED_AT`, but not the run id (`src/dsl41/runner_journal.py:1377`, `src/dsl41/runner_journal.py:247`).
- **BUG-76**: The engine's `stale_plan` and `update_in_progress` refusals cannot fire through the server, whose one preparation slot and STOPPING check exclude both. Only tests that call the engine reach them (`src/dsl41/runner_control.py`, `_update`).
- **BUG-77**: Lowering does not enforce the vendor's character set or its length limit for a job name; its directory-component check only refuses names containing `/` or a NUL byte, or equal to `.` or `..`; a catalog read from saved JSON or from a store is not checked (DL-494).
- **BUG-80**: Canonical rendering is not a fixpoint for a subcommand line whose subject is only a block comment before an inline `job_type:` (`insert_job: /* c */ job_type: c`): the first pass prints two spaces after the colon and the second prints one (F2). The line has no job name and lowering refuses it.
- **BUG-83**: The setting `engine.set_job_attribute_environmentals` changes no launch. `runtime_policy.attribute_environment` (`src/dsl41/runtime_policy.py:485`) has no caller under `src/`, so no command receives `__job_name`, `__machine`, `__run_machine`, `__box_name` or `__max_exit_success`; `inherited_environment` does not remove those names from the engine's own environment; `docs/simulation-coverage.md` marks the setting `supported`. No decision entry rules the setting.
- **BUG-84**: Lowering's `[n-retrys]` text says "expected an integer from 0 through 20" but checks digits only (`src/dsl41/ir.py:1122`), so `n_retrys: 21` passes `build` and `lint`; only the runner's preflight enforces the range (`src/dsl41/runtime_policy.py:420`).

#### Tests, tooling and docs

- **BUG-94**: The Bash guard takes the line after a quoted `'<<X'` word for a heredoc body and drops it, so a `git` command on that line is not judged (`scripts/hooks/bash_guard.sh`, `drop_heredocs`). Found in the review of DL-517.
- **BUG-82**: On macOS the wrapper reads its own and the command's start token with `ps` after it has started the command and before it writes the spawn record (`src/dsl41/runner_wrapper.py:462`). Where `ps` cannot be executed, the wrapper ends with an uncaught `PermissionError`, the attempt is `unobservable`, and five such attempts hold the job. Seen only inside a sandbox that denies `ps`; Linux reads `/proc`.
- **BUG-11**: Barrier cleanup kills a hung wrapper but not its command group, orphaning the commands. Kill the group through the live wrapper first (`tests/update_wiring_barrier.py`, `kill_wrappers`).
- **BUG-12**: In the Codex macOS sandbox both real-terminal TUI cases held `recovery_other` as "interrupted attempt held" despite correct geometry. Cause unknown; reproduce in a supported environment (DL-424).
- **BUG-21**: The peer alarm does not reliably stop Codex at its deadline; one build ran 4.5 h (`scripts/peer.sh:67-73`).
- **BUG-22**: `test_socket_commands_report_plain_connect_errors[missing-serve]` once exceeded its 5 s child timeout with no output. Cause unknown; diagnose on recurrence (`tests/test_cli_control_read_errors.py`).
- **BUG-23**: Merge-train tests run real setup commands with `production=True` and `--command-timeout 5`, so slow setup can stop the train early. The nonzero-exit assertion at `tests/test_merge_train_rework.py:572` also accepts a timeout; see also :67 and :273.
- **BUG-24**: TERM or INT after process creation but before the `try` at `scripts/merge_train.py:169` skips timeout and group cleanup. `Popen.__exit__` then waits for the command to end; the signal-test driver would wait out the fake's 300 s lifetime.
- **BUG-25**: The equal-stamp test's `first-look` case passes without the fix; only `last-stop` proves update takes no step during catch-up (DL-433).
- **BUG-27**: Darwin EPERM tests fake both killpg and `ps`, so real `ps` output for zombie groups is untested (DL-431).
- **BUG-29**: Workflow teardown raises tag-removal errors in `finally`, hiding a simultaneous setup failure except in `session.json` (`examples/workflows/tests/conftest.py`).
- **BUG-30**: The TUI terminal model clears the screen on unlisted non-painting controls, including autowrap `ESC[?7l` and kitty keyboard codes, which Textual sends at start and exit. Later ones cause labelled timeouts, never false passes (`tests/tui_terminal.py`).
- **BUG-31**: A CI Python 3.12 worker inherited `COLUMNS=80` and `LINES=24` from an unknown setter; the TUI driver drops both at spawn, masking the leak. Any leaking test must restore them (`tests/tui_terminal.py`).
- **BUG-35**: Restart-faults evidence relies on CI, not drill-local `readable_evidence`, and nothing asserts that export precedes `podman rm`. Errno tests sit under a Linux-only module skip (PR #311).
- **BUG-36**: The restore drill deletes its hook ledger without restoring it, and a fake `podman rm` branch cannot fail. A regular-file `wal` and a dangling `journal.jsonl` link get generic genesis messages (PR #316; `tests/test_rehearsal_ci.py`).
- **BUG-37**: Linux test containers need `--init` to avoid zombies in three cleanup tests. Two after-edit hook tests require a Git checkout (PR #317).
- **BUG-38**: DL-447 lacks a blank separator because the line-ceiling test counts it against DL-446 (PR #317).
- **BUG-40**: The semantic-review trigger's "the rules DL-225 names" and "reader-docs drafting exception" cannot be understood without opening decisions (`docs/agents/review.md`, `docs/agents/coordination.md`, DL-457).
- **BUG-41**: PID-file tests assume TERM-trap readiness after `sleep(0.2)`. Make the child ignore TERM before it writes its PID (`tests/test_engine_stops.py`).
- **BUG-42**: `test_b2_changed_host_requires_restart_before_reread` is misnamed: reread only reports, update refuses (`tests/test_main_config_restart.py`).
- **BUG-43**: No `store_config` test refuses reordered jobs at the same retained revision. Only `src/dsl41/runner_update.py:867` guards it, because `catalog_hash_v2` sorts keys (`src/dsl41/canon.py:91`).
- **BUG-44**: The clock drill's `timeout.txt` labels as `actual_us` a time measured from the unit assert, about 4 ms before process start (`examples/nightbank/deploy/clock-drill.sh:236`).
- **BUG-51**: Fix commits and replacement PRs require fresh train records (`scripts/merge_train.py:520-579`).
- **BUG-52**: A closed PR blocks reuse of its branch name with `pr-head-stale` (`scripts/merge_train.py:761-791,815`).
- **BUG-53**: An open PR on a queued non-head branch stops the train with `other-queued-pr` (`scripts/merge_train.py:857-863`).
- **BUG-55**: The local train pytest budget exceeds 1800 s under machine load; cause undiagnosed (`scripts/merge_train.py:1142`).
- **BUG-62**: The Ubuntu service drill's storage row failed once: `test_frozen_unit` compares a run root that a live engine is writing (`examples/nightbank/deploy/storage_probe.py:271`).
- **BUG-64**: After an engine restart whose new trace is already longer than the terminal UI's cursor, the UI does not see the restart: it skips the earlier entries, and a job's count of scheduler refusals can include entries twice (`src/dsl41/runner_tui.py`, the cursor check; DL-484).
- **BUG-65**: A start that a run window postponed carries no origin when it is refused at the opening, so it prints every time and `rehearse` does not list it. The timer would have to carry the source, which changes derived state: do it with the next state-machine version step (DL-484).
- **BUG-85**: Five texts state what the code or the contract does not: the module docstring of `src/dsl41/file_processing_charts.py` cites statechart-engine §11 for "restoring a durable state runs no actions", which §11 does not state; the docstring of `_execution_input_preflight` (`src/dsl41/runner_preflight.py`) names three inputs and the function checks two, `envvars` and `chk_files`; the docstring of `test_manual_known_unsupported_inventory` (`tests/test_simulation_register.py`) names `deploy.md` for a table the test reads from `authoring.md`; `docs/runner-design.md` §6a says the wrapper writes `status.json` and then reaps, without the path where the spawn record could not be built or written (DL-502). The web recipe's start script in `docs/deploy.md` names the control socket of a run root `example`, while the page's install steps use the root `nightbank`.
- **BUG-87**: The train's rebase proof compares top-level tree entries: `signatures` calls `git diff-tree --raw` without `-r` (`scripts/merge_train.py`). After a clean rebase onto a base that changed another file under the same top-level directory, the two signatures differ although every changed blob is identical, and the train stops with `rebase-review-required`.
- **BUG-103**: Four lint rules still speak for the retired backend (DL-424): the texts of L008 and L016 mention it, and L014 and L020 exist only for its mapping (`src/dsl41/lint.py`). Drop the two mentions; decide whether L014 and L020 are retired or restated for this runner (DL-530).
- **BUG-115**: A store written before DL-582 that holds an `outcome` record whose wrapper `ended_at` is not a timestamp fails every start with exit 1: rebuilding the open table parses it (`src/dsl41/runner_journal.py`, `outcome_end`). DL-582 keeps new records from holding one; the stored-state checks are to refuse the stored one by name with exit 2.

## Features

### Next, in priority order

- **FEAT-2**: Select and act on jobs by `application` and `group` in the CLI and TUI.
- **FEAT-3**: "we plan to spec and implement the clean (QUEUE)": an update that stops nothing. Every running job it names finishes on its old definition, and the update applies once, after the last of them has ended (DL-522). Needs a specification first: holding the named jobs' starts in that mode can leave a running box unable to end.
- **FEAT-4**: Provide `dsl41 backup` to capture the store and open-attempt records consistently online, with accepted restoration evidence.
- **FEAT-5**: Support `update NAME...` for partial apply.

### Unranked

- **FEAT-42**: Build and check the single-package recipe with the UI profile. Its step 3 downloads, copies and installs `requirements-base.txt`, which omits the terminal UI that the web service runs for each tab; `scripts/export-release-inputs.sh` also writes `requirements-ui.txt`, and the recipe has not been built or checked with it (`examples/single-package/README.md`).
- **FEAT-43**: Let the web service check a person again while a tab is open. `serve_people` calls the site's `resolve(headers)` once, when the tab opens, so a role removed later keeps its level until the tab closes (limit L2 of the web recipe in `docs/deploy.md`). Until then, restarting the web unit ends every open tab (`src/dsl41/runner_web.py`).
- **FEAT-47**: Three throughput items for an estate of several hundred jobs; none limits one today. A `status` reply is built and encoded whole for every poll, the largest cost of an idle engine with a client attached (`ControlServer._status`, `src/dsl41/runner_control.py`). `pop_due` recomputes the instants of a `start_mins` schedule on every pop (`src/dsl41/runner_scheduler.py`, `start_mins_instants` in `src/dsl41/timezones.py`). `timers_for` sorts a job's timers for every projection (`src/dsl41/oracle_state.py`).
- **FEAT-48**: Lint texts that take reading. L010 names the sorted set of a cycle, not a path through it with the atom behind each edge. L022 and L023 repeat the rule's explanation in every finding; say the finding per line and the explanation once (DL-530).
- **FEAT-49**: A feed that stays armed and starts one run of a box for each arrival of its file. JIL has no such job: a file watch is one-shot, and the vendor's continuous file trigger only writes an alert. Needs a design first: what counts as a new arrival, what an arrival during a run does, and what a restart does with an arrival seen but not started.
- **FEAT-50**: The archive database keeps verified copies of the journal rows retention prunes (DL-543, DL-545). Still to build: the access log's lines (`perimeter.jsonl`), copied on their own timer, keyed by file generation and byte offset, with a stored position that survives expiry and is checked before resuming (the design is settled, not built).
- **FEAT-51**: The engine does not say when its transition coverage began. On a root upgraded in place the terminal UI's alarm part therefore reads incomplete until an alarm of each kind is stored above the earlier build's gap, or retention prunes the gap (DL-541). Let `status` or `transitions` report the time of the first covered record, so the viewer can tell a gap older than the alarm window from one inside it.
- **FEAT-52**: The suite's time in CI is held by a few files. With four workers and one test file per worker at a time (DL-354), `tests/test_cascade_depth.py` alone keeps one worker for about six and a half minutes of a fourteen-minute run: twelve of its tests take 30 to 45 s each on the hosted runner. The next are `tests/test_explain_causes.py` (one test, 82 s), `tests/test_engine_stops.py` (one test, 65 s) and the restart sweeps (30 to 48 s a case). Measured on run 45262147898, `test (3.13)`, 828 s in all (DL-552 prints the list in every run). Decide per file whether the test needs its size on every run, or the file should be split so the workers share it.
- **FEAT-53**: The terminal UI waits silently for a job's log that retention removed (a job removed and added again after its last run's files went, DL-557). Say that the file is gone.
- **FEAT-56**: While the terminal UI is disconnected its job table keeps the last known states with no mark; only the subtitle and one console line say so.
- **FEAT-57**: Suspend and resume the engine: an operator stops new starts, does a piece of work (an update, for one) and lets starts go on again. Today an update's stop list is decided at its admission, so a changed job that starts just before it is stopped too. Not designed.

### AutoSys parity gaps

These are vendor features dsl41 does not have. They are listed without an order.

- **FEAT-59**: `sendevent -T` processes an event at a later time, and `-U` cancels an event not yet processed. Every dsl41 `sendevent` verb applies at once and nothing queues an event (`src/dsl41/cli_control.py`, `sendevent`).
- **FEAT-61**: The `COMMENT` event, and `sendevent -C`, write a comment to the scheduler log, for one job or for none. `--claimed-actor` is the only free text a job event carries (`src/dsl41/cli_control.py`, `sendevent`); nothing in `src/` names `COMMENT`.
- **FEAT-62**: `sendevent -F` processes a file of events as a batch. dsl41 sends one event per call; `off-hold-all` is one fixed sweep (`src/dsl41/cli_control.py`).
- **FEAT-63**: `sendevent -P` sets an event's priority, 1 to 1000, default 10. `sendevent` has no such option (`src/dsl41/cli_control.py`).
- **FEAT-64**: The `DELETEJOB` event deletes a job, or a box with its jobs. Nothing in `src/` names it; a definition goes away by an edit of the estate and `update` (see `auto_delete` under Known limits).
- **FEAT-65**: The `AGGREGATE` event aggregates or deletes job, alarm and scheduler statistics, and `autoaggr` reports them. Nothing in `src/` names either.
- **FEAT-66**: Alarms dsl41 does not raise: `MAX_RETRYS` (restart limit reached), `STARTJOBFAIL` and `FORKFAIL` (the job could not be started), `KILLJOBFAIL` (a kill failed), `QUEUEDJOB_STARTFAIL` (a queued job could not start), `CHASE` (a lost job found) and the manual `ALARM` event. A failed spawn feeds FAILURE and the `job_failure` hook with no alarm (`src/dsl41/simulation_register_rows.py`, the `Failed=wrapper_spawn_failed` row); a KILLJOB's list ends in KILL, which the wrapper sends if the command outlives the earlier signals (`docs/runner-design.md` §6a); an alarm is never a store record of its own (`docs/runner-design.md`, §12).
- **FEAT-67**: The vendor's internal exit codes -655 (restart limit reached), -656 (job not started) and -657 (`chase` found no process). dsl41 outcomes carry cause text instead; nothing in `src/` names the codes.
- **FEAT-68**: The service desk attributes `service_desk`, `svcdesk_attr`, `svcdesk_desc`, `svcdesk_imp`, `svcdesk_pri` and `svcdesk_sev`, and in 24.2 the help desk family `helpdesk`, `helpdesk_alarm_types`, `helpdesk_attr`, `helpdesk_suppression_time` and `helpdesk_template`, open a ticket when a job fails. Lowering refuses them as unknown attributes (`src/dsl41/ir.py`, `_Lowerer._lower_job`).
- **FEAT-69**: The attributes `blob_file` and `blob_input` give a job an input blob, from a file or inline. Lowering refuses them as unknown attributes (`src/dsl41/ir.py`, `_Lowerer._lower_job`).
- **FEAT-70**: Reports dsl41 does not give: `autorep -G %` (every global; `query global` and `query globals` read named globals only, `docs/control-protocol.md`), `autorep -V` and `-X` (resource and external instance reports), `job_depends -r` (resource needs and whether met) and `job_depends -t` (the conditions of jobs due in a window; `query timers` gives each job's next tick only).
- **FEAT-71**: `forecast` reports the job flow over a date range of a live scheduler. dsl41 has no live equivalent; `rehearse` runs an estate on a virtual clock offline (`README.md`).
- **FEAT-72**: `chk_auto_up` tells whether the scheduler and its servers are up. Nothing in `src/` names it; any `query` answers or fails.
- **FEAT-73**: `cron2jil` converts a crontab to JIL. Nothing in `src/` names it.
- **FEAT-74**: `REPLY_RESPONSE` answers a job waiting in WAIT_REPLY. It follows job types dsl41 does not have: no job type waits for a reply.

### After shipping

#### Reliability

- **FEAT-6**: Close G-config, G-semantic/clock, G-update, G-soak, G-history and G-upgrade ([integration test inventory](docs/integration-testing-inventory.md)).
- **FEAT-39**: Make the store's open `dispatch_pending` records the only list of owed starts. Today each is mirrored by an item in `Engine._deferred` or `Engine._held_starts`, and `Engine.defer` only refuses a second item for one record. Deriving the barrier's starts from the store changes the order of a timer-owed start against a stored replacement and against an inherited start, so it waits until the restart sweep covers held starts and drains (`src/dsl41/runner.py`, `_finish_recovery`).
- **FEAT-41**: Add restart-sweep scenarios for a held start, a drain with its stops and restarts, and a box that fails and starts again in one cascade (`tests/restart_sweep.py`). A first cut of the cascade scenario failed the sweep's determinism check under load, so none of the three is in the suite.

#### Qualification

- **FEAT-7**: Close G-artifact, G-access, G-recipes, G-retire and G-package ([integration test inventory](docs/integration-testing-inventory.md)).
- **FEAT-8**: Test recovery across a real reboot in a throwaway VM. Injected boot-ID tests close G-boot for this release (PR #318; DL-433, DL-436).

#### Maintenance

- **FEAT-11**: Close the G-correction and G-wargame gaps ([integration test inventory](docs/integration-testing-inventory.md)).
- **FEAT-12**: Arrange acceptance of the main 071c312 architecture review and its advisory findings; `scripts/arch_check.py` reports the current count.
  The proposed follow-ups are unimplemented; no new runtime bug is demonstrated.

  - Inspect update ingress typing and completion delivery ([runner](src/dsl41/runner.py), [update](src/dsl41/runner_update.py)). Require a concrete locality gain and unchanged recovery, commit and reply order. Current evidence does not justify a completion coordinator.
  - Trace one job consequence through the [chart](src/dsl41/job_chart.py), [cascade](src/dsl41/oracle_cascade.py), [writers](src/dsl41/oracle_writers.py) and [intents](src/dsl41/oracle_intents.py). Preserve lazy reads and event/write/effect order; refactor only for a demonstrated reduction in required context.
  - **Proposed alert requirements**: Agree job and engine/host conditions, independent detectors, deadlines, delivery owners, receipt evidence and allowed loss, including an engine hang or unavailable host helper. Define these before designing durable delivery. Current [best-effort delivery](docs/runner-design.md#4-engine-loop--single-writer) stays unchanged.
  - **Parked**: Prove replay representation savings without duplicating validation ([journal](src/dsl41/runner_journal.py)). Package moves also wait for a proven ownership seam and navigation gain.
  - Improve the existing document routes for [admission](docs/blocks/admission.md) between current authority, component explanation and how-to, without copying contracts.

- **FEAT-38**: Rule the behaviour that the code has and no decision entry rules. The documents state these two and cite no entry: the preflight refusal codes `job-class`, `permission`, `auto-delete`, `shell`, `external-instance`, `fw-execution`, `notification-unsupported`, `notification-hook`, `heartbeat-unsupported` and `runtime-attribute` (`src/dsl41/runtime_policy.py`, `job_policy`; `docs/runner-design.md`); the join of repeated `ulimit` lines in lowering (`src/dsl41/ir.py`; `docs/ir-design.md`, `docs/authoring.md`). The frozen contracts leave these four out because no entry rules them: the `; limits=<json>` suffix of a `spawn_failed` text (`src/dsl41/runner_wrapper.py`); the reread answer's `settings_sources` (`src/dsl41/reread_worker.py`); the text of the note `leaked: <n>, left running` (`src/dsl41/runner_stops.py`; DL-431 rules the behaviour, not the text); the answer to a subscription's non-integer `since`, where `null` is accepted (`src/dsl41/runner_control.py`).
- **FEAT-15**: Replace placeholder update identities and client replies with types that need no fake token, revision or catalog (`src/dsl41/runner_control.py`, the `UpdateRequest` in `_update`; `src/dsl41/cli_reload.py`, `update_reply_of`).
- **FEAT-33**: Check that a difference label is unique within a job record. Labels such as `passthrough.description` and `kind` are unclear (DL-482).
- **FEAT-34**: Put the job name last in the neutral `query status` table, so no column is padded to the longest name; long names make the table about 140 columns wide (DL-482).
- **FEAT-35**: Give `query status JOB` a readable layout; it prints a raw field list with engine-wide fields mixed in (DL-482).
- **FEAT-36**: Land the operating-rule changes the owner approved on 2026-11-10: the gate runs once, after the reviewers accept a rework round; the gate is one script in git, with `ps` installed in the Linux run; after an owner ruling a wording-only finding may take two more rounds without asking; an owner "do now" waives the plan round of rule 53 for a change in one module that touches no contract, stored format or state machine.
- **FEAT-18**: Cap concurrent container slices at two.
- **FEAT-19**: Triage Dependabot updates in one batch.
- **FEAT-20**: Collect hosted evidence for a code PR, a docs-only PR, each workflow dispatch and the first nightly runs with notification; then activate `workflow-examples-required` with owner approval.
- **FEAT-21**: Make every container rehearsal and wargame green on main: `scripts/wargame.sh`, `examples/nightbank/deploy/drill-*.sh`, `.github/workflows/service-drill.yml`, `examples/dst-drill/` and `.github/workflows/dst-drill.yml`.
- **FEAT-22**: Make every documentation page state the built v2 design in one voice, without retired terms or contradictions.
- **FEAT-23**: Show drain, deadline and interruption evidence in control and TUI views. The TUI banner already shows an update and the jobs it still stops. Until then use `dsl41 query status` and the `dsl41 engine stop` exit status.
- **FEAT-24**: Shorten `docs/runner-design.md`, `docs/control-protocol.md` and `docs/access-model.md`. Keep every rule.
- **FEAT-25**: Improve `dsl41 decompile` output for import, configuration, execution and maintenance as a JIL migration starting point, with a migration guide on synthetic estates. Keep canonical equivalence, explicit conditions and the closed fold registry. Start with [file processing](examples/file_processing/README.md).
- **FEAT-26**: Apply pending estate edits at engine start. Deferred: "defer now, until we have cleaned up state machines, then reassess" (owner, 2026-11-10). It was sized at eleven source files and 700 to 1,000 lines. The UPDATE chart step it waited for is built (DL-488). Today restart restores the stored catalog and socket `update` applies edits (DL-437, DL-463, DL-468).

## Known limits

- A wall clock below engine time holds ticks and timers until it catches up, with no bound; `status` shows `clock_hold` (DL-493).

- Standby starts empty; acceptable for the first system's idempotent jobs. State continuity is deferred.
- All jobs run under the engine account; per-job accounts are unsupported and deferred.
- On an estate with an access file, every process under the engine's account, a batch job included, can state any person and any role through `as` (DL-499; [deploy.md](docs/deploy.md), "Serve people behind the authenticating proxy", L1).
- Cross-instance conditions `s(JOB^INST)` are refused: one instance is scheduled and another instance's status cannot be resolved.
- `permission` is refused: per-job edit and run rights would duplicate control-socket authorization ([access-model.md](docs/access-model.md)).
- `auto_delete` is refused: it would edit the site's configured estate, and reload would restore the job.
- `job_class` is refused: concurrency limits come from AutoSys agent configuration, not JIL; a site setting is deferred.
- `heartbeat_interval > 0` is refused: AutoSys documents no exact heartbeat producer or re-arm contract; process liveness is not a heartbeat.
- `notification_template` and `notification_alarm_types` are refused: their lookup and filter grammar and defaults are undocumented; `send_notification` adds no per-job delivery.
- `n_retrys` has no effect on BOX or FW jobs: 1–20 warns as known-unsupported at startup and reread, zero is quiet, other values are refused (DL-469). A CMD job retries in the live engine only: `play` and `rehearse` do not retry, and rehearse marks such a producer `inconclusive_retries` (DL-485).
- A per-job JIL `shell` attribute is refused: `engine.job_shell` selects the shell for every CMD job (DL-492).
- `profile` and `std_*` files on FW jobs are refused: file watchers launch no job process to consume them.
- AutoSys command syntax has no shim; job scripts must call `dsl41` commands.
- Run roots that a binary from before f115ec7 updated with a changed `job_shell`, `job_profile`, `std_file_mode` or `set_job_attribute_environmentals` keep the old stored profile and refuse restart.
