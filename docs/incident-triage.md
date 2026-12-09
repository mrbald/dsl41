# Find a job's cause and send the intervention

This page is for an operator on shift with AutoSys operations experience.
It lets them find a job's cause, send an intervention and hand a dsl41 fault to the maintainers.
The rest of the track is under **Operator** in the
[README's Documents section](../README.md#documents).

## Set the variables and the account

Use the executable and run root for the engine you are investigating.
For a foreground training run, keep the variables from the
[Nightbank quick start](../examples/nightbank/README.md#quick-start) and go
straight to [the job's state](#read-the-jobs-state).
For an installed service, read its unit on the run host:

```sh
systemctl cat dsl41-engine.service
```

Use its `ExecStart` version in the variables below:

```sh
DSL41=/opt/dsl41/releases/<version>/bin/dsl41
RUN_ROOT=/srv/dsl41/runs/nightbank
S="$RUN_ROOT/control.sock"
```

Replace `<version>` with the installed version before running commands.
Socket commands use `DSL41_SOCKET` when `-S`/`--socket` is omitted; an explicit
flag wins, and missing both is an argument error (DL-459).
These paths match the [single-engine installation](deploy.md#install-the-package-and-unit).
Run the commands below as the service account for its owner-only socket and
run-root files. Use root or the site's journal-reading account for systemd
output. With an access map, your own account needs `read` for queries and
`ops` for interventions; a socket tier grants no filesystem access.
[Reread and update require ops, and stop requires adm](access-model.md#10-the-verb-table) (DL-567).
Replace `NAME`, `REV`, `EVENT` and `N` with the job, its revision, the chosen
verb and the last trace sequence read. Use `0` for a fresh trace read.

<a id="check-the-engine-and-the-period-first"></a>
## Check the engine and stored revision first

1. Read the engine unit's state and exit status:

   ```sh
   systemctl show -p ActiveState -p ExecMainStatus -p NRestarts dsl41-engine.service
   ```

2. Read its output:

   ```sh
   journalctl -u dsl41-engine.service -n 100 --no-pager
   ```

3. Query the engine, including its lifecycle and configuration revision:

   ```sh
   "$DSL41" query status -S "$S"
   ```

Query exit `0` means the engine answered, even if a job failed.
Exit `2` means refusal or a communication failure; read the error text.
`engine` is STARTING during catch-up, RUNNING while serving, or DRAINING
during stop. `config_rev` identifies the applied estate; `update` identifies
an update still stopping jobs. Follow the [status contract](control-protocol.md#4-query-verbs-frozen-response-shapes)
for the response fields.

If the engine cannot answer, continue with the
[engine-down evidence collection](#escalate-a-dsl41-fault).
Run exit `2` is a startup refusal; exit `6` is a time-half fault; exit `7`
is a statechart fault. Do not loop restarts of exits `6` or `7`.
[Recovery](deploy.md#recover-after-the-engine-or-box-dies) explains what to
preserve and which checks can refuse a restart.

## Read the job's state

1. Read the job's JSON:
   ```sh
   "$DSL41" query status --json -S "$S" --job NAME
   ```

The engine prints full status names, not two-letter codes. Use the
[status fields](control-protocol.md#4-query-verbs-frozen-response-shapes)
and [generated job lifecycle](job-chart-lifecycle.md) to distinguish queued,
live and terminal jobs. `SUCCESS` can also follow an operator's
`CHANGE_STATUS` or a noexec bypass; it does not alone prove a command ran.

`--brief` selects the neutral table (DL-482):
`JOB  TYPE  STATUS  SINCE  RUN  EXIT  FLAGS  BOX  REV`.
`query status` defaults to focused groups; `--style neutral` selects that same
table. A filtered `--brief --job NAME` prints only that job's row, without a header or summary. `query status NAME` shows one job in full.
Its status label can include attempt or cleanup notes. Use `query status --json` for evidence.
`status_at` and `exit` use `-` when absent.
Flags: `I` means `on_ice`, `H` `on_hold`, `N` `on_noexec`, `A` `armed`; they join without separators, and a job with none shows `-`.

Hold, ice and noexec are modes; a job on hold or on ice keeps its status, except that `ON_ICE` on a `QUE_WAIT` job dequeues it and settles it `INACTIVE` (DL-50).
`log_out` and `log_err` name the current run's output targets for a `CMD` job, which exist once the run has written; they are null for a `BOX` or `FW` job.
A filtered summary row is `job CMD INACTIVE - 0 - - - 1`; `REV` is last.

`state_rev` is the value that `sendevent --expect` takes; the [query contract](control-protocol.md#4-query-verbs-frozen-response-shapes) defines the fields.

| AutoSys habit | dsl41 command |
| --- | --- |
| `autorep -J job` (one summary row) | `"$DSL41" query status --brief --job NAME -S "$S"` |
| `autorep -J job -d` | `"$DSL41" query status --job NAME -S "$S"` |
| `autostatus -J job` (one row) | `"$DSL41" query status --brief --job NAME -S "$S"` |
| Test job success from a script | `"$DSL41" query is-success --job NAME -S "$S"` |
| Test job failure from a script | `"$DSL41" query is-failed --job NAME -S "$S"` |
| `autostatus -G` / `autorep -G` | `"$DSL41" query global -N GLOBAL -S "$S"` |
| Read several named globals | `"$DSL41" query globals -N GATE -N REGION -S "$S"` |
| Follow journal records as they happen | `"$DSL41" query subscribe --since N -S "$S"` |
| Watch the jobs in a terminal | `"$DSL41" ui -S "$S"` |
| `autorep -q` | `"$DSL41" query spec --job NAME -S "$S"` |
| Run history (`autorep -r`) | `"$DSL41" runs "$RUN_ROOT" --job NAME` |
| `job_depends -c` | `"$DSL41" query deps --job NAME -S "$S"`; `"$DSL41" query explain --job NAME -S "$S"` |
| `autosyslog` | `"$DSL41" query trace -S "$S"`; `"$DSL41" journal "$RUN_ROOT"` as the service account |
| `sendevent -E X -J job` | `"$DSL41" sendevent EVENT -J NAME -S "$S"` |
| `sendevent -E SET_GLOBAL` | `"$DSL41" sendevent SET_GLOBAL -G NAME=value -S "$S"` |
| `sendevent -E CHANGE_STATUS` | `"$DSL41" sendevent CHANGE_STATUS -J NAME --status STATUS --exit-code CODE -S "$S"` |

These are task equivalents, not interchangeable flags. `sendevent` takes its
event as a positional argument. The supported events are listed in
[the sendevent contract](control-protocol.md#3-mutating-verb-sendevent). Use
`sendevent --help` for their options. CHANGE_STATUS's `--exit-code` is optional; `CODE` is an integer
exit code. In SET_GLOBAL, `NAME` names the global to set.
For KILLJOB, `-k LIST` selects an ordered list of numeric signals ending in 9.
The list holds at most 64 signals.

`query status` prints focused groups with full host-local timestamps;
`--json` keeps complete UTC JSON. `--brief` prints the neutral table. Exit 0 means
an answer, not job success. The predicates print the current status and exit
0 on a match or 1 otherwise. `is-failed` matches FAILURE or TERMINATED.
Queries exit 2 on an error. `runs` reads run-root files only; it needs no
socket or running engine and exits 0 on success or 2 on a read error.
`query subscribe` prints the acknowledgement, then journal records as JSON lines.
`--since N` sends only records after sequence `N`. It exits 0 at your interrupt
and 2 when the engine closes the stream; resubscribe with `--since` set to the
last sequence read. `ui` exits 2 on a denied status read, a missing `ui` extra or
an unreachable socket. Quitting it leaves the run alone.
The [intervention procedure](#send-the-intervention) explains sendevent's
0/2/3/4 outcomes and recovery after an unknown result.

To preview or apply edited definitions, follow [Reload a changed estate](deploy.md#reload-a-changed-estate):
`"$DSL41" reread -S "$S"` reads current launch-config and glob inputs and stages the read;
`"$DSL41" update -S "$S" NAME --wait` applies that read, with the `NAME` reread printed, and
`--reread` in place of `NAME` reads and applies in one go (DL-463, DL-569).
No config selector or stop-consent argument is used.

## The job has not started

1. Read the condition:
   ```sh
   "$DSL41" query explain -S "$S" --job NAME
   ```
2. Read the upstream jobs, globals, downstream jobs and box membership:
   ```sh
   "$DSL41" query deps -S "$S" --job NAME
   ```
3. Read pending timers and the next calendar tick:
   ```sh
   "$DSL41" query timers -S "$S"
   ```
4. Read the planned dependency waves:
   ```sh
   "$DSL41" query plan -S "$S"
   ```

`plan` covers the AND-success skeleton; `plan_cycle` names a cycle.

**Condition false.** `query explain` names each atom and its truth value.
For a global atom, `actual` gives its effective value; `null` means never set.
`SET_GLOBAL` can correct a global; `FORCE_STARTJOB` bypasses the condition (SEM-23).

**On hold (`H`).** `query status --brief` shows the flag.
`OFF_HOLD` clears it; read [its start effect](#send-the-intervention) first (SEM-21).

**On ice (`I`).** `query status --brief` shows the flag.
`OFF_ICE` clears it; [the intervention differences](#send-the-intervention) cover re-evaluation.

**Armed (`A`).** `query status --brief` shows the latch on an `INACTIVE` job.
A queued start keeps the latch until the job starts (SEM-32).
Before `OFF_HOLD`, read [its start effect](#send-the-intervention) (SEM-21).
`DISARM` clears only the latch; it changes no status and starts nothing (DL-158).

**Resource queue (`QUE_WAIT`).** `query status` identifies the queue wait.
If an ended job still holds units, `RELEASE_RESOURCE` targets that holder to free them.

**Box not `RUNNING`.** `query deps` names the box; a plain start of the member writes `START_REFUSED` to `query trace`.
`STARTJOB` on the box starts a new box run and resets the jobs it contains to `INACTIVE`, except a `STARTING`, `RUNNING` or `QUE_WAIT` job and everything inside a subbox in one of those states (SEM-10).
`FORCE_STARTJOB` on the member bypasses the box gate instead (SEM-23).

**Tick missed during downtime.** Restart skips and records missed ticks;
nothing fires late. Read the unit output from the incident window:

```sh
journalctl -u dsl41-engine.service --since "YYYY-MM-DD HH:MM:SS" --no-pager
```

Engine start output reports one total and one line per affected job,
sorted by job name. Jobs on ice and jobs already armed on hold at start are left out.
Held jobs that are not armed and noexec jobs count
(DL-476, DL-483):

```text
engine was down 2026-07-01T09:00:00 to 2026-07-01T11:05:00; 4 scheduled starts were missed and will not run late
  poll_30m: 4 missed, last 2026-07-01T11:00:00
```

Times use the engine host's local display (DL-473). `dsl41 run --ui` prints
the report after RESUME commits, before the UI opens. With no missed slots to report, this output is silent.
See [outage bounds](deploy.md#recover-after-the-engine-or-box-dies) for what
`from` and `to` mean after an unclean stop or a backward clock step.
The RESUME decision in `engine.db` records each affected job with its count and first and last missed slot (DL-591).
Catch-up needs an explicit `FORCE_STARTJOB` after checking downstream effects.

**Outside `run_window`.** `"$DSL41" query spec -S "$S" --job NAME` shows the loaded window.
`FORCE_STARTJOB` still respects it; the next start follows SEM-33.

## A start was refused while the box was running

1. With the engine running, find the refusal in `query trace`. This command
   uses `jq` to select refusals for one box. Replace `nightly` with its name.

   ```sh
   box=nightly
   "$DSL41" query trace -S "$S" --since 0 |
     jq --arg box "$box" '.entries[] | select(.job == $box and .transition == "START_REFUSED")'
   ```

2. Read the refusal fields. `start_source=scheduler` identifies a scheduled
   request. `control` identifies a control request. An absent source means the
   origin is unknown. `refused_status` and `run_number`, when present, give the
   state and run at that instant.

3. Read the box's schedule and member names, then read the unfiltered trace.
   Work backward from the refusal to the start of the box run. Its `cause`
   tells you what started it. Follow the members forward to see which were
   still active when the next request arrived. A trace that begins at a
   restart may omit the opening transition.

   ```sh
   "$DSL41" query spec -J "$box" -S "$S"
   "$DSL41" query deps -J "$box" -S "$S"
   "$DSL41" query trace -S "$S" --since 0
   ```

   With the engine stopped, run `"$DSL41" journal "$RUN_ROOT"` and follow the
   box and its members in time order. Each line gives the time, job,
   transition and cause. Both the live JSON trace and `rehearse --format json`
   include the structured refusal fields when available.

These selected entries come from the JSON trace of a rehearsal of `nightly`,
a box with one member. Times and causes are shortened here.

| Time | Job | Transition | Cause or refusal fields |
| --- | --- | --- | --- |
| 10:01:00 | nightly | `INACTIVE->STARTING` | `STARTJOB event (scheduler)` |
| 10:01:00 | extract | `INACTIVE->STARTING` | `box 'nightly' started` |
| 10:02:00 | nightly | `START_REFUSED` | `start_source=scheduler`, `refused_status=RUNNING`, `run_number=1` |
| 10:02:30 | extract | `RUNNING->SUCCESS` | Member completed |
| 10:02:30 | nightly | `RUNNING->SUCCESS` | All members succeeded |

The 10:01 tick started the box. Its member was still running at the 10:02
tick, so that request started no second run. The box completed when its member
finished. The UI groups repeated scheduler refusals. The
[trace](control-protocol.md#4-query-verbs-frozen-response-shapes) shows the
individual refusal entries still available to inspect.

## The job is late

1. Read the trace after the last sequence read:
   ```sh
   "$DSL41" query trace -S "$S" --since N
   ```

A run that has not started by its `must_start_times` deadline writes `MUST_START_ALARM` to the trace, and one not complete by its `must_complete_times` deadline writes `MUST_COMPLETE_ALARM`; the deadlines hang on the schedule slot, not on elapsed run time, and neither alarm changes control flow (SEM-34).
`"$DSL41" query timers -S "$S"` lists the job's pending `must_start`, `must_complete` and `term_run_time` timers.
When `term_run_time` passes, the engine ends the run `TERMINATED`.
For a synthetic hung-job exercise, use [Nightbank](../examples/nightbank/README.md#quick-start)
and its incident settings.

## The job failed or was terminated

Job logs can hold credentials. Check their contents before sharing them.

1. Read the files named by `log_out` and `log_err`, as the service account for files under `$RUN_ROOT`; replace the path placeholders:
   ```sh
   tail -n 100 -- LOG_OUT LOG_ERR
   ```
2. Read the trace after the last sequence read; use `0` for all trace entries the engine currently serves:
   ```sh
   "$DSL41" query trace -S "$S" --since N
   ```
3. Read this job's run history as the service account:
   ```sh
   "$DSL41" runs --job NAME "$RUN_ROOT"
   ```

Default logs are `$RUN_ROOT/logs/<job>.<run>.out` and `.err`.
Paths prefixed with `>>` append. A leading `>` truncates a regular file before
each launch, including a replacement attempt after restart (DL-460). An
unprefixed `std_out_file` or `std_err_file` path appends under the default
`engine.std_file_mode = "append"` and truncates before each launch under
`"truncate"` ([deploy](deploy.md#what-the-main-config-selects), DL-492). Earlier-attempt
output can therefore be absent. See [output preparation](runner-design.md#6-adapters)
for interruption limits.
The site rotates those external files between runs.

The trace's `transition` and `cause` name what happened.
Reset its cursor to `0` when `baseline_id` changes or `last_seq` falls below
the cursor. A restart from a snapshot can begin with `RESTART`; `CONFIG`
marks a configuration change. Trace is a view, not complete retained history.
Correct the application's fault before sending an intervention.

## The job shows RUNNING or STARTING and nothing runs

1. Read the job's full status, including attempt and interruption evidence:

   ```sh
   "$DSL41" query status --json -S "$S" --job NAME
   ```

2. Read its stored run history:

   ```sh
   "$DSL41" runs --job NAME --format json "$RUN_ROOT"
   ```

A `BOX` has no process; `query deps` names its members.
A live `FW` polls a file; its `watching` field identifies the watch.
For a `CMD`, read `attempt.state`, `after`, `cause` and `note`.
An attempt in `STOPPING` waits for its wrapper's exit, and `attempt.since`
says when its stop began; a command that survives its KILL keeps it there.
Nothing is looked for after an attempt ended: a helper its command left can
still run until the next engine start ends it (DL-576, DL-580). Do not infer
a missing process from status alone.
Command evidence is under `runs/<job>.<run>/<ordinal>/` in the run root;
`spawn.json` and `status.json` identify that attempt.
Do not signal an unverified PID or edit those records.
A log line `is not a timestamp: dropped` or `is missing: dropped` names a
time field the engine dropped; the outcome stands. The line says when a dropped end is the
journal's time, for a completion, and when it is unknown, for an
interruption. A record the engine refused is named in the log while it
runs. After a restart a refused `spawn.json` beside a readable status is
one log line, `the start time and pid are unknown`, and no quarantine.
Any other refusal is named in the quarantine's note, which is the held
job's `interrupted` evidence when the plan holds the job (DL-582).

An engine death ends the attempt. Before it serves, a restart ends every
process carrying the run root's cookie and logs one line naming the pids it
sent TERM and KILL to; a failed signal is one more line, each distinct scan
error one line, and what it missed is left
running (DL-580). A restart can launch a replacement of the same run; marked
non-idempotent jobs, quarantined records and the attempt limit can hold
instead. Read `interrupted` before releasing a hold.
The [recovery procedure](deploy.md#recover-after-the-engine-or-box-dies)
explains natural completions, interruptions and residual cleanup.
A quarantined engine input or repeated cleanup fault needs
[escalation](#escalate-a-dsl41-fault).

## Send the intervention

Read the [intervention contract](control-protocol.md#3-mutating-verb-sendevent)
and the [job's interruption requirements](authoring.md#62-write-every-job-to-survive-interruption).
An intervention can start or end work; choose it from the cause before sending it.
For `CHANGE_STATUS`, add `-s STATUS` to the form below.
For `SET_GLOBAL`, use `-G KEY=value` instead of `-J NAME`; read `REV` with `"$DSL41" query global -N KEY -S "$S"`.

1. Send the chosen verb with the revision from the read:
   ```sh
   "$DSL41" sendevent EVENT -J NAME -S "$S" --expect REV
   ```
2. Read back the effect; for `SET_GLOBAL`, repeat the global query above instead:
   ```sh
   "$DSL41" query status --json -S "$S" --job NAME
   ```

| Exit | Meaning and next action |
| --- | --- |
| `0` | Applied; read back the effect. |
| `2` | Refused: the request was not admitted to the engine's store; a perimeter receipt may exist. |
| `3` | Rejected; the engine logs the rejection. `precondition_failed` means the target moved: re-read, then decide again. `engine_apply_faulted` means [escalate](#escalate-a-dsl41-fault). |
| `4` | Unknown; the event may still apply. Re-read before deciding on a retry. |

For exit `4`, any retry repeats the same arguments with the printed `--request-id`, `--expect`, `--baseline` and `--claimed-actor`; stderr prints them before the first write.
Keep the same user, host and actor envelope (DL-391).
Retry only while the store retains the original request; the default journal
retention is 90 days, and pruning also depends on snapshots and open work.
An unchanged baseline does not prove the request remains retained.
The [retry contract](control-protocol.md#3-mutating-verb-sendevent) rules this limit.
A refused retry says nothing about the original; re-read the target.

- `FORCE_STARTJOB` clears a non-live job's hold or ice first; the flag stays cleared (SEM-23).
  A force on `STARTING`, `RUNNING` or `QUE_WAIT` starts nothing: the command exits `0` and the trace shows `START_REFUSED`.
  A job with a schedule fault rejects the start and keeps those flags.
- `OFF_ICE` re-evaluates nothing; the condition must recur (SEM-20).
  A member of a `RUNNING` box that has not run in that run sits the run out; `FORCE_STARTJOB` still starts it.
  That is the default `next-run` value of the [`off-ice-in-running-box` switch](runner-design.md#8a-semantic-switches).
- Taking an idle manual job or box off hold leaves it ready for a later STARTJOB (SEM-21, DL-599).
  A job with a satisfied start condition, an armed schedule or an eligible place in a running
  box can start on release. A held waiter can proceed through the queue scan.
- A job with `schedule_halt` keeps its ordinary run status. Read the fault in the status
  answer and repair the reported cause. Apply an update for any definition or calendar
  change. Read the job's current revision, then send `CLEAR_SCHEDULE_FAULT` with the
  command above. If the engine reports `schedule_fault_unresolved`, the earlier fault
  is still active. For a job without a schedule, a successful clear lets the next
  eligible input start the job. For a scheduled job it qualifies future slots. A job in
  `QUE_WAIT` gets a queue scan in the clear's input, so it starts at the clear if its units
  are free and no waiter ahead blocks it (DL-600). Clear leaves operator hold
  and ice in place. [Clear contract](control-protocol.md#3-mutating-verb-sendevent)
- The engine ignores `ON_HOLD` or `ON_ICE` on a `STARTING` or `RUNNING` job (SEM-21, SEM-20).
- Send `KILLJOB` to members, not boxes.
- `CHANGE_STATUS` cannot set `QUE_WAIT`; the engine reports `status_not_injectable`.
- `"$DSL41" off-hold-all -S "$S"` sends one `OFF_HOLD` per job on hold at its status read.
  Exit `1` means at least one did not report applied; read each job's line, because an unknown one may still apply. `--dry-run` lists the jobs and sends nothing.
  The sweep cannot be retried as a whole.

## When the socket refuses

For query exit `2`, read the command's error text.
A missing socket reports `control socket PATH: REASON` with `No such file or directory`.
A missing socket alone does not identify a cause;
[check the unit and engine](#check-the-engine-and-stored-revision-first).
`access_denied` says `PRINCIPAL holds HAVE tier; ACTION needs NEED tier`.
An armed access map writes the denial to [`$RUN_ROOT/perimeter.jsonl`](access-model.md#6-receipts-the-perimeter-journal) and syncs it; a storage failure can leave no receipt, and the request stays denied.

## A start refuses a stored value

The engine stays down with run exit `2`, and the unit does not restart it.
Its last line reads `STORE: unreadable WHAT: FAULT; nothing was changed: keep the run root as it is and escalate this line as a dsl41 fault (incident-triage)`.
`WHAT` names a journal record and its seq, a snapshot and its seq, or the store's first or newest record.
`FAULT` names the field and the value.
A configuration row that does not read names its rev the same way, and a stopping update's plan names its token and directory.
The value was written once and is read at every start, so another start prints the same line (DL-585).

1. Keep the root as it is. Do not edit or delete its store, plans or spool to bypass the refusal.
2. Collect the evidence in [Escalate a dsl41 fault](#escalate-a-dsl41-fault).
   `dsl41 journal` and `dsl41 runs` still read such a root, unless the refused value is the
   snapshot itself: then both exit `2` and name it. A record they can leave out, such
   as an attempt's outcome or a plan, is named in one `warning:` line on standard error, and
   the rest is shown without it. A row that does not decode, or an input, a decision, a
   configuration's record or row, or a seeded global that does not read, ends them with exit
   `2` and the same kind of line. Keep their output and their warning or refusal lines.
3. To run before the repair, [restore a backup](deploy.md#take-a-backup-for-restore) of the root taken before the named record.
   Move the refused root aside for diagnosis, as the restore steps say.

A running engine reads each snapshot back before it stores it. One it cannot read ends the
engine with exit `1` and `engine failed: the snapshot this engine writes: unreadable snapshot
at seq N: FAULT; this snapshot was not stored and the earlier one stays; the engine stops:
report this line as a dsl41 fault (incident-triage)`. The unit restarts it from the earlier
snapshot.
Report the line as in [Escalate a dsl41 fault](#escalate-a-dsl41-fault).

## Escalate a dsl41 fault

Escalate `dsl41: statechart error`, `dsl41: input quarantined`,
`engine failed:`, unexplained shutdowns, or engine exit `6` or `7`.
A normal `engine stopped: clean_shutdown` is a stop record, not a fault.
A `dsl41: the store's close failed: ...` or `dsl41: the run root's lock release failed: ...`
line comes after the exit code was decided; the code stands (DL-581).
Keep statechart report lines whole. A job's own exit code and logs belong
to the application. The TUI banner's `FILES CHANGED on disk, not read` and
`N pending source changes; run dsl41 reread -S SOCKET` report pending sources.
The pending-count line prints only when N is above zero (DL-483).
To adopt the sources, [review an update](deploy.md#reload-a-changed-estate): `dsl41 reread`
and `dsl41 update NAME`, or in the TUI `u`, then `a` and `y` in its update pane (DL-571).

An update never restarts a box (DL-559). A root an older build wrote is refused at start by
its IR-F version (DL-561). A start that refuses with
`config intent restart_boxes [...]: an update that restarts a box is retired (DL-562)` found
such an update in a root of this build's IR-F, which no build writes: the root is unchanged,
and this build completes no such update. Escalate it as a dsl41 fault.

Evidence can contain credentials or private estate data. Check every file
before sharing. Preserve the original run root; do not delete or edit its
store, plans or spool to bypass a refusal.

1. Collect the engine unit's journal from the incident start:

   ```sh
   journalctl -u dsl41-engine.service --since "YYYY-MM-DD HH:MM:SS" --no-pager
   ```

2. Collect the unit definition and its executable selection:

   ```sh
   systemctl cat dsl41-engine.service
   ```

3. Record the selected executable's version:

   ```sh
   "$(dirname "$DSL41")/python" -c 'from importlib.metadata import version; print(version("dsl41"))'
   ```

4. With the engine up, collect the job status:

   ```sh
   "$DSL41" query status --json -S "$S" --job NAME
   ```

5. With the engine up, collect its available trace:

   ```sh
   "$DSL41" query trace -S "$S" --since 0
   ```

6. With the engine down, replay the retained store as the service account:

   ```sh
   "$DSL41" journal "$RUN_ROOT"
   ```

7. Collect run history whether the engine is up or down:

   ```sh
   "$DSL41" runs --format json "$RUN_ROOT"
   ```

   These offline readers need no socket or source estate files. Exit `0`
   means read; exit `2` means refusal. Preserve the refusal text if replay
   fails. Retention can limit history; `partial` or `UNKNOWN` is evidence of
   missing history, not an inferred application result.

8. Attach the selected `/etc/dsl41/dsl41.toml`, `engine.toml`, relevant
   `plans/` and attempt spool records after checking their contents.
   Record `config_rev`, `request_id` and the request envelope when available.
9. Attach the job's `log_out` and `log_err` after checking for credentials.

## What this page does not cover

- Installation, startup, drain and recovery: [deploy.md](deploy.md).
- JIL edits and rollback by a reviewed candidate: [reload a changed estate](deploy.md#reload-a-changed-estate).
- Application idempotence and manual hold release: [authoring contract](authoring.md#62-write-every-job-to-survive-interruption).
- Read access at a desk: [access model](access-model.md#1-the-model).
