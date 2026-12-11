# Runner design — executing IR-F with AutoSys semantics

For the architect: this page describes execution, durability and recovery.
The [architect track](../README.md#documents) links the related contracts.
Access policy is covered by [access-model.md](access-model.md).

Status: frozen (DL-41); a frozen item changes only through a decision-log
entry. This document is normative for the runner in the same way that
ir-design.md is normative for the compiler. The runner is prod grade (E1,
§7), runs in two time domains (E2, §9), and serves the web behind a proxy
or a tunnel (E3, §11). The engine owns every attempt (DL-424).

## 1. Mission and scope

The runner is a production-capable **single-node** executor of CatalogIR
with AutoSys semantics (E1). One engine does two duties:

- **run** — the engine owns real workloads on the local machine: wall
  clock, real processes, durable state, and a control surface.
- **rehearse** — a virtual clock plus scripted adapters test and show an
  estate's behavior (a 24h estate in seconds) with the *same engine code
  path*. Thus rehearsal results are evidence about production behavior.

These items are explicitly not in scope (§12): an HA/clustered scheduler
and a multi-node agent fabric. Access control is `docs/access-model.md`
(DL-146). A single-node resource/load manager is in scope (DL-50), because
estates carry locks that they rely on for correctness; the oracle honors
these locks as capacity buckets, and preflight refuses the unmodelable.
Here, prod grade means
durable, resumable, auditable, and loud about everything that the runner
does not do. Prod grade does not mean highly available.

Lifecycle stance (DL-41a): the default is **tethered**. Engine death
terminates all jobs, and the record is durable even under `kill -9` (§6a).
There is no detached supervisor tier (§6a Tier 1, DL-424).

## 2. Position in the pipeline

The runner consumes IR-F (`CatalogIR`) through the compiler's loaders
(JIL → ast_jil → lowering, or the DSL surface). IR-G stays derived, and the
runner does not consume it: `plan` walks the AND-success skeleton over IR-F
(§8) and the UI lays out boxes from the catalog's own `box_name`. The
runner adds **no semantics**: the oracle is the single semantics
authority. The runner
contributes effects (processes, files), wall time, durability, and a
control surface.

## 3. Architecture — functional core, imperative shell

```
              ┌─ engine daemon (asyncio, one process per run) ──┐
 wall clock ─▶│  Oracle.feed / .advance   ◀── pure core         │
 completions ▶│  dispatch table ──▶ JobAdapter (subprocess/FW)  │
 control ────▶│  SQLite store (engine.db, DL-428)              │
              └───────────────┬──────────────────────────────────┘
                              │ control socket (unix domain, JSON lines)
                ┌─────────────┴─────────────┐
                │ Textual app (thin client) │
                │  terminal: dsl41 run --ui │
                │  browser:  dsl41 serve    │
                └───────────────────────────┘
```

The cut line follows the oracle's event contract:

- **Oracle → shell**: the oracle emits every internal transition as a
  STATUS event (`_write` → `_emit`). An emitted
  `STATUS(job, STARTING)` *is* the dispatch instruction, and only for the
  engine's own start of the job's current run (§4).
- **Shell → oracle**: the shell injects a completion as
  `STATUS {job, run_number, …}`. A normal exit carries the raw exit code
  only, and the oracle applies the SEM-09 / DL-33 boundary itself
  (`exit_is_success`). **Adapters never classify an exit code.** The two
  outcomes that have no exit code carry the status the shell observed
  instead: an observed kill is `{status: TERMINATED, cause}`, and a spawn
  failure or an unobservable exit is `{status: FAILURE, cause}` (§6, §7).
- **Oracle keeps**: KILLJOB termination, term_run_time auto-TERMINATE
  (dossier §5, timer-heap scheduled), run_window closer-edge (SEM-33), SLA
  alarms (SEM-34), box folds, ON_ICE/ON_HOLD/ON_NOEXEC (SEM-20/21/22),
  SEM-32 arm-and-wait (Q3; DL-54, DL-58).

For the real-time shell, the runner adds two methods to the oracle:

- `next_timer_due() -> datetime | None` — a read-only look at the timer
  heap, so that a real-time shell knows when to wake. In the oracle, timers fire
  lazily inside the next `feed()` whose `at` reaches them. A wall-clock
  shell cannot be sure that an external event will arrive.
- `advance(now: datetime) -> list[Event]` — fires the timers due `<= now`
  without an external event. It runs the same timer drain as `feed()`,
  under the same non-decreasing time discipline.

Both are deterministic and pure-core-compatible. Bisimulation (§13) pins
that `feed`-only and `advance`+`feed` schedules produce identical traces.

The engine uses more of the oracle than these two methods. `fork` and
`batch` (`InputBatch`) serve admission (§7, DL-428).
There is no remote routing (DL-425). `trace_since` serves the
control `trace` verb (DL-310). The cascade's bound is §4's item cap
(DL-351). Constructing an oracle raises the process's recursion limit to
the fixed `RECURSION_LIMIT` and never lowers it (DL-351, DL-352).

## 4. Engine loop — single writer

One asyncio task owns the Oracle (the Oracle is not reentrant). The event
sources are: the adapter completion queue, control connections, the
scheduler (§5), and the oracle's own timers. Each iteration does these
steps:

1. `next_wake = min(oracle.next_timer_due(), scheduler.next_occurrence(),
   clock.next_sleeper_due(), first queued event)`.
2. The clock waits (§9). A real clock sleeps until `next_wake` and wakes
   early when the queue gains an event. A virtual clock jumps.
3. Check the input before admission, using a fork for dry application,
   then apply it to the live oracle through `feed()` / `advance()` and
   commit its input and decision together (§7, DL-428). The oracle runs a cascade of instant
   starts on its executor's worklist, iteratively, and stops a cascade that
   does not end at an item cap set by the estate's job count (DL-351).
4. Release the decision answer after that transaction commits
   (§7, DL-425, DL-428).
5. Dispatch what the decision implies, in emitted order
   (`runner_admission.dispatch_plan`, `Engine._dispatch`): each start
   appends its `dispatch` record and then launches; each kill cancels the
   live task.

The writer finishes a step before another task runs, and no thread writes engine
state. A process report (a record, a wrapper exit, a timeout, the end of a stop
sequence, an adapter completion) runs between writer steps and takes effect in that
turn, before a request queued earlier or a timer that is overdue. The plan's feed to
the oracle is a later queued input (DL-523).

In the real domain `Engine.now_admitted()` gives the latest of the wall,
the admission frontier and the last value it gave (DL-493). Present records
and queued steps that mean now take this stamp. Requests keep arrival order,
including `stop_requested`. Heap keys equal the queued stamps.
After deduplication, admission reads its cap without remembering it and
keeps a chosen stamp between the frontier and engine time. Only a value
given as a stamp is remembered. Ticks, timers and catch-up steps keep their computed instants.
A recovered completion keeps its recorded end between the frontier and
engine time; `ended_at` carries the recorded end unchanged.
`Frontiers.admit` guards the non-decreasing invariant: a stamp below the
frontier reaching it is an engine bug.
The loop's due check, horizon floor and owed-answer check read engine time
without remembering it. Outside a hold, the horizon is floored at the
frontier; inside a hold, at engine time. Admission does not wait for the
wall to catch up.
A wall below engine time holds ticks and timers until it catches up, with
no bound. A job started in the hold gets relative timers late by the
remaining gap. The per-instant event budget resets on raw wall readings.

Dispatch table (emitted event → effect → what applying it does):

| emitted                                   | effect | applying it                     |
|-------------------------------------------|--------|---------------------------------|
| `STATUS STARTING`, job_type CMD           | SPAWN  | start a LocalCommandAdapter task |
| `STATUS STARTING`, job_type FW            | SPAWN  | start a FileWatcherAdapter task |
| terminal status, job has a live task      | KILL   | cancel the adapter task (see below) |
| `MUST_START_ALARM` / `MUST_COMPLETE_ALARM`| none   | trace, UI and the optional site status hook (DL-446) |
| anything on a BOX                         | none   | none (folds are oracle logic)   |

An effect is applied only after its decision is durable, and a start only
after its `dispatch` record is. A start the engine decided is wanted until
its run ends, and never after (the start rule below, DL-551). The row is the
last check at launch: a start the row has moved past (a terminal status, a
status that is not live, or another run number) is not launched
(`spawn_superseded`, DL-232). The local adapter's wrapper is the engine's
child, and the FW adapter starts no process.

The terminal-status row makes KILLJOB and term_run_time work with no
adapter timeout logic: the oracle decides, the shell kills. The shell's own
act is the cancellation; what a cancellation costs is the adapter's
business. A CMD cancellation goes to the command's wrapper, which signals the
command pgid (§6a) and records the outcome (DL-576). An FW cancellation only stops polling — a watch owns
no process. ON_NOEXEC needs
no row. The SEM-22 bypass emits SUCCESS and never emits STARTING, so
nothing spawns by construction. The alarm row writes no store record of its
own: emitted events are never recorded in the store (§7), so an alarm exists in the
replayed trace. The optional hook observes a newly committed alarm without
adding a delivery record (DL-446).

**Site status hook (DL-446).** Main TOML `[engine] status_hook` is an absolute
executable path. Omission disables it. No arguments, expansion or shell parsing
are accepted. Wrong types, empty or relative paths and NUL refuse with exit 2.
A missing or nonexecutable target is a logged delivery failure, never a startup
blocker. `status_hook_long_running_s` is a strict nonnegative integer, default
`0` (global threshold disabled). A positive job `max_run_alarm` overrides it in minutes
× 60; zero or absence keeps the global threshold. An effective zero disables that job's
long-running notifications (DL-469). Both host settings load on restart.
Reread reports a change; update refuses until a restart loads them (DL-463).
Rehearsal never executes hooks.
One selected TOML byte sequence supplies the hook, host and reported launch
settings. A fresh capture refuses if that file changes during preparation.

The engine captures live writes in transition order and queues them only after
their admission commits. Recovery admissions and committed time-half effects
are included. Dry application, historical replay and request deduplication
produce no notifications. Initial and restored flags and no-op writes are silent.
Hook observations skip rows with no catalog job (DL-500).

| Event | Observation |
| --- | --- |
| `job_failure` | Every actual transition from another status into FAILURE at `OracleWriters._write`, including BOX and injected statuses. Carries resolved Boolean `alarm_if_fail`, default true (DL-469). |
| `job_terminated` | Every actual transition from another status into TERMINATED. Carries resolved Boolean `alarm_if_terminated`, default true; that default is unverified against AutoSys (DL-469). |
| `alarm` | A SEM-34 timer emits `MUST_START_ALARM` or `MUST_COMPLETE_ALARM`. These deadline alarms are independent of hook flags, notification attributes and runtime thresholds (DL-469). |
| `job_hold` | A false→true `on_hold` write at `OracleWriters._flag`, including auto-hold and interruption hold. |
| `job_long_running` | Once per RUNNING interval per engine invocation when admitted time minus its `status_at` reaches its effective per-job or global threshold. Check once per second and recheck the row before enqueueing. A failed engine enqueues none, because its rows may be ahead of its store (DL-563). Restart may notify again. Scheduling is unchanged. |
| `engine_refused` | Startup reaches exit 2 after valid hook settings were obtained; attempt delivery before exit. |
| `engine_down` | The systemd failure unit activates. It observes unit failure, not every engine crash. |

Each invocation receives one UTF-8 JSON object and newline on stdin, then EOF:

```json
{"v":1,"id":"UUID4","event":"job_failure","at":"UTC RFC3339","host":"hostname","run_root":"/absolute/path","job":"name","run_number":1,"transition":"RUNNING->FAILURE","exit_code":1,"unit":null,"threshold_s":null,"alarm_if_fail":true,"alarm_if_terminated":null}
```

Every key is present in every payload, including both alarm flags; unavailable or
inapplicable values are null (DL-469). False flags do not suppress events; site hooks
choose whether to alert. Hook annotation readers use defaults on missing or invalid
annotations and cannot interrupt admission or another job's long-running check.
`run_number` describes the observed row, including alarms. `transition` is the
oracle transition or marker, otherwise null. `threshold_s` applies only to
long-running notifications. `exit_code` is the code supplied by a `job_failure`
transition, or the literal `2` for `engine_refused`; otherwise it is null.
An old code retained in the row is never used. Consumers ignore unknown fields and
unknown events (DL-469). Incompatible changes increment `v`. The hook protocol is `v=1`.

One asynchronous worker consumes a FIFO of 64 events, at most 16 KiB per event.
Overflow and oversize drop the newest event. Diagnostics count failures and
are rate-limited. Each notification invokes at most one process during this
engine invocation. There is no retry, spool, replay or durable delivery record.
Crash and shutdown may lose queued events; shutdown drops the backlog.
A five-second monotonic deadline covers spawn, stdin and exit. Process creation
and process I/O run off the engine's event loop. After every invocation, including
exit 0 and timeout, TERM remaining group members, allow 0.5 seconds, then KILL.
Use the remaining 0.5 seconds to verify group cleanup and reap. The worker holds
the concurrency slot until cleanup completes; unconfirmed cleanup disables
delivery with a diagnostic that is never rate-limited away. Shutdown requests
cleanup without waiting for a stalled spawn. A retained off-loop owner cleans up
a child that appears late, including after the caller's loop closes. No later
invocation starts while that owner is unresolved. Hook and logging errors never
reach admission or dispatch.

The child runs as the engine account with `argv=[path]`, cwd `/`, umask 077,
closed inherited descriptors and exactly `PATH=/usr/bin:/bin` and `LANG=C` in
its environment. It receives no job environment or profile. Its stdout and
stderr are discarded. Same-UID execution trusts the hook; the boundary cannot
confine malicious hook code. Hooks must not detach: group cleanup cannot contain
processes that escape with `setsid`.

The engine unit sets `OnFailure=dsl41-engine-down.service`. The oneshot calls
the installed `dsl41-status-hook` helper with literal hook path, run root and
engine-unit arguments. It reads neither TOML nor the store. It uses the same
delivery bounds, account and child environment, `Restart=no`,
`TimeoutStartSec=7` and `KillMode=control-group`, without recursive OnFailure.
Installation must match the TOML and helper hook paths. At most one engine
hook and one failure helper run concurrently. Both Ubuntu and EL8 service
drills exercise systemd's platform-specific restart behavior.

**The start rule (DL-551).** A start the engine decided is wanted until its
run ends, and never after. One fold over each input's trace reads which runs
the input began and ended (`runner_admission.fold_runs`), from each job's run
number before the input. A status entry that carries a number sets the job's
current run: the engine's `->STARTING` of a start, or the `->SUCCESS` of an
ON_NOEXEC bypass (DL-537). A numbered `->STARTING` begins a start. An entry
that takes the job out of STARTING and RUNNING ends the current run. A move
between STARTING and RUNNING ends nothing. A CHANGE_STATUS overwrite writes
STARTING with no number: it begins nothing, and vendor parity launches
nothing (DL-550). This holds also where the run number moved with no
dispatch: after an ON_NOEXEC bypass, or for a box retyped to a command.

The two STARTING rows spawn only for a start the input began and did not
end, at that start's own emitted STARTING. Starts go in the order the input
made them; kills keep their emitted positions. The **ghost-run gate** keeps a
start to one: its run must be past the last one this engine dispatched.

A start that waits keeps its `dispatch_pending` record: one held behind an
unsettled attempt of its job or an update, deferred while a restart recovers, or pending while
the engine drains. The input that ends its run discharges that record in the
same transaction. So does the `config applied` record of an update that
removes or retypes its job. No release launches it. A restart owes a start
its replay derived with no record only while no later input ended its run
and no later update removed or retyped its job. An operator's STARTING on the row afterwards launches nothing, live or at a
restart.

An earlier build can leave a pending record open for a run that ended. The
restart discharges it, and launches nothing, where the replayed tail shows
the run ended: an input ended it, or an update removed or retyped its job,
before or after the record. An ended run is never wanted again. Where the
tail shows no end of the run, the record is carried out as recorded. So is a
dispatch or a pending dispatch that an earlier build recorded for an
injected STARTING (DL-550). Going back a build brings the old behaviour back.
Its replay from genesis can derive, and launch at a restart, a start this
rule suppressed. It also launches a waiting start whose run ended when an
operator set the row STARTING before the start's release.

**Stale-completion gate.** Completions carry `(job, run_number)`. Every
completion enters the common admission order (§7). The dry apply rejects
one whose run_number does not match
the current one, or whose row is not STARTING or RUNNING: a terminal
status, a status an operator injected, such as INACTIVE, or QUE_WAIT after
a restart queued behind a reservation (DL-235). An INACTIVE cascaded from the
job's box (SEM-18) counts as injected (DL-242). The admission commits the completion and its rejection decision together,
with the reason; no `drop` record is written.
This gate closes the race between a natural exit and a concurrent
KILLJOB/term_run_time kill. The gate must live in the shell. The oracle
contract deliberately lets injected STATUS overwrite terminal statuses
(sendevent CHANGE_STATUS parity). Thus, if a late completion is fed
through, it silently rewrites history.

**The end of `dsl41 run` (DL-581).** Every way out of `_serve_run` goes through
one end in two parts: a refusal before or under the lock, a failed replay, a
refused bind or access map, a start's rollback, an interrupt and the normal
end. A refusal the command makes before `_serve_run` (a missing config, a
catalog that does not load, the genesis check, the first preflight) holds no
lock, store or engine, and exits 2 as before, with no signal protection.
The settle comes first. It shuts down what the run started, with the join
timeouts it has: the attached TUI, the loop, the control server and its
handlers, then the hooks, pending replies, tasks and worker joins. What the
engine met is read before the TUI is detached. The lifecycle's shutdown
record and the snapshot that covers it are written in the loop, so a failed
write of either fails the engine and the run exits 1. A fault met in the
settle counts. A statechart error turns 0 or 1 into 7, as one a subscriber
meets while the server closes or the TUI exits does, and keeps any other
code, an established 6 or 2 included. Any other fault, a TUI whose own exit
raises or returns nonzero included, turns 0 into 1. The code is decided once,
at the end of the settle, and not from the failure latch alone, so a
time-half stop's 6 stays 6. An exception no step caught gets the code the
verb gave it: 2 for an `EngineError`, and under `--config` also for a
`RereadRefused` or an `OSError`; 7 for a statechart error; else 1 with its
traceback. That code is never below what the engine had already met: 7 after
a statechart error, 6 after a time-half stop. A `KeyboardInterrupt`, a
`SystemExit` or a cancellation settles what the run holds, best effort, and
goes on unchanged. The settle's three outer stages, the loop's join, the
server's close and the engine's shutdown, each run in the `finally` of the one
before, so an interrupt in one stage does not skip the next. Inside the
engine's shutdown the hooks, replies, tasks and worker joins run in sequence. The limit: a
cancellation of the main task while an attached TUI is open leaves the TUI's
task to asyncio's own cleanup after the unlock; once the run's handlers are
installed, no signal cancels the main task. The `shutdown_during_startup` fallback record and the
`engine_refused` delivery are best effort and come before the leave. A
second stop signal keeps its meaning during a drain.
The leave ignores TERM, INT and HUP from its start to the process's end. A
stop or reload that a signal queued before then does nothing. Then the leave
cancels the loop's stall watchdog, closes the store and releases the lock,
each step on its own. A step that fails is one line in the engine's log, and
the code stands, 0 included: every commit is durable before it. The release
is the run's only one: a start refused under the lock `dsl41 run` supplied
leaves the lock to the leave, while a start that took its own lock, as
`rehearse` does, still gives it back itself. The last line, `engine stopped:
...`, is one unbuffered write after the store's close and the unlock. A
standard stream whose flush fails at the leave is pointed at `/dev/null`, so
the interpreter's own flush at exit cannot fail on it. The limit: a stream
that breaks after the leave and is written to after it can still turn the
code into 120. The signal handlers of `dsl41 run` are plain handlers of the
main thread that queue their callback on the loop. They are outside
asyncio's registry, so the loop's close sets no default over the ignore. A
signal that lands in the instant before the loop sleeps is taken at its next
wake, within a second while the engine serves. SIGHUP reloads an armed
access map once its reload handler is installed, before the control socket
answers. From the start of the serve, before the lock, until then, it writes
one line and changes nothing. A restart's inspection closes are guarded the same way.

## 5. Scheduler — the calendar the oracle deliberately lacks

The run profile supplies clock and calendar settings. `JobTimer` computes recurrence
from a detached `TimerSpec`. The oracle owns the job's settled boundary and optional
pending occurrence, and the loop delivers that occurrence through ordinary admission
(DL-591). Bare oracle scripts may supply their own STARTJOB inputs. With a job
`timezone`, the engine resolves the name per SEM-35 (DL-62):
`zoneinfo` first (case-insensitively -- the vendor value is not
case-sensitive), then the instance's ujo_timezones table supplied as
`--timezone-map` (the `autotimezone -l` listing; Alias/City entries chain
at most five reads, the vendor's own bound), then -- only without a map --
the unique-zoneinfo-city default (Zurich -> Europe/Zurich, a preflight
WARN). Zone names whose zone data are identical count as one city candidate;
names with different data stay ambiguous (DL-477). POSIX fixed offsets
(`GMT+5`, `IST-5:30`) resolve west-positive;
POSIX strings with dst rules refuse. On a one-hour DST change at 02:00
local, `start_times` and `start_mins` follow the `dst-start-times` switch
(§8a, DL-260). The default is the vendor's rules. A start time in the
missing hour then ticks in the first minute of 03:00, with its minute as
seconds (2:05 ticks at 3:00:05); that is the one tick that is not on a
whole minute. The runner injects `STARTJOB` at the
tick and then computes the next occurrence. The scheduler fires
**unconditionally** at the tick. SEM-32 arm-and-wait on a false condition (Q3, DL-58) and
run_window closer-edge handling (SEM-33) stay oracle-side, exactly as in
simulation.

`run_calendar` / `exclude_calendar` resolve against the loaded calendar
export (DL-56). A **standard** calendar's date rows (`mm/dd/yyyy` with an
optional `HH:MM` or `HH:MM:SS` tail — the export sample stamps `00:00:00`,
Q9/DL-60) become an explicit day set and a per-day row-tick map. Seconds
truncate, because ticks are minute-grained. Day-eligibility is
membership for `run_calendar` (SEM-31: XOR `days_of_week`) minus
`exclude_calendar`'s days (SEM-31: subtracts from whichever is active).
The runner evaluates eligibility on the job's LOCAL day. When
`start_times`/`start_mins` are present, they are the ticks. With NEITHER,
a run_calendar job fires at each row's own time: bare rows at 00:00, an
extended (generated) day always at 00:00. Job-level times override row
times (E11, DL-58). Exclusion stays day-level.
A calendar with no eligible day at or after the anchor makes the job
**dormant**: no next occurrence, dropped from the tick map, never an
error. A finite date list that runs out is the calendar's stated meaning,
not an error. When this is already true at start, preflight WARNs (§8).
The runner interprets **extended** calendars (DL-57). `autocal.py`
implements the SEM-36..39 doc-freeze: candidate generation from the
date-condition keyword grammar, the O/S/N/W/P disposition pipeline, and
uniform blind `adjust`. Each job timer reads it through a windowed membership cache.
The interpreter refuses loudly only what it genuinely
cannot interpret: unknown and doc-defective tokens, missing holcal/cyccal
dependencies, and degenerate walks. Open composition corners run on
pinned deterministic defaults (DL-59). Nonzero adjust with an N/W/P
action uses the pipeline order (replace, then blind shift — Q8b).
All-exclusive compound rules evaluate literally as includes (Q8d).
Same-date holiday/non-workday collisions take the holiday action (Q8a,
DL-58). Cycle-bound calendars exhaust to dormancy exactly like
explicit date lists. Unbounded rules scan to a 60-year dormancy ceiling
(a leap-day-weekday conjunction can legally gap ~40 years). Materializing
a refused calendar to a standard one is the workaround.
A matching pending occurrence retains its original due instant independently of admission
time. Busy jobs settle the skipped slots when they become idle. Rehearsal uses the
same job ownership and computes cadence expectations from detached bounded intervals.

**Scheduled-start faults (DL-596).** The engine computes a selected job's own
start decision on discardable state. If that calculation raises unexpectedly,
the engine discards its tentative writes and effects. It commits the job's halt
and a `start` receipt with the tick decision, preserving the authorized time
half. The receipt names the original slot and token. Replay uses the receipt.
The engine attempts one stderr diagnostic after commit.

When A and B are due at the same instant and A's start decision faults, A
halts at its slot and B receives its ordinary admission at that instant.
A failure in the relay, deadline arming, admission calculation or start write
also halts the job (DL-597). Raw store read failures and invariant errors stop
the engine before the failing admission writes. The committed prefix and the existing cascade-cap
disposition stand. The [clear contract](control-protocol.md#3-mutating-verb-sendevent)
governs release of the halt.

A member, a condition referencer and a queued job each own their start
decisions (DL-598). A fault halts the job being evaluated. The box start,
completion or control input that triggered the evaluation continues. A box
with a halted, unstarted member can stay running while it waits for that
member. Clear allows the member's next eligible start. The clear of a queued
job also asks for a full queue scan in its own input, so a cleared waiter that
fits leaves the queue at the clear (DL-600).

## 6. Adapters

`JobAdapter` protocol: `async run(job_ir, run_number, ctx) -> AdapterResult`,
where `AdapterResult` is `int | Terminated | Failed`. An `int` is the raw
exit code, and only the oracle classifies it. `Terminated(cause)` reports a
kill the wrapper observed. `Failed(cause)` reports a completion with no exit
code — a spawn failure, or the E7 unobservable case. A cancelled adapter must
never report. An adapter that owns a process group must kill the whole group
before the cancellation finishes.

**LocalCommandAdapter** (CMD): an engine-side task that spawns the per-run
**wrapper** (§6a) and awaits it. The wrapper runs `<shell> -c <script>`.
The applied `engine.job_shell` selects the shell, default `/bin/sh` (DL-492).
The setting is an absolute path whose final name is `sh`, `dash`, `bash` or `ksh`;
the config refuses any other value. Preflight refuses one that is not an executable
file (code `shell`). The engine executes the shell under that path and hands it
`-c` and the composed line; what the line does is the shell's behavior, and a site
that sets a shell other than `/bin/sh` checks its own jobs under it (DL-497).
`engine.job_profile` is one literal absolute path, with no `$` and no NUL.
The adapter composes one line: `. <quoted site path> || exit $?; . <quoted job path> || exit $?; <command>`.
Each profile part is present only when set, site `engine.job_profile` first,
then job `profile`. With `engine.job_exec` on, the command part is `exec <command>`
when the command is one program by its absolute path with plain arguments
(`runtime_policy.exec_command`): the program then replaces the shell and is the
job's process. Every other command, and every command with the setting off, its
default, is composed as written. The launch keeps which of the three it was, and
SEND_SIGNAL's admission reads that fact (DL-586). Paths use shell quoting. The shell reads the line before
sourcing either profile, so a profile's alias does not rewrite the command.
Profile exports reach every part of the command, including `b` in `a & b`
(DL-492). A failing profile exits the whole script with its status (E5).
A command that is only a comment ends 0 after succeeding profiles, as without a profile (DL-492).
The child applies the job's `ulimit` pairs
after restoring signals and before starting the shell; a profile can
lower them. An exec or limit-setting failure records `spawn_failed`.
The command runs in its own pgid
*separate from the wrapper's* (§6a). The wrapper's `status.json` is the
**sole data channel** for the outcome. The wrapper's exit only tells the
engine to read it. KILLJOB, including `term_run_time` and terminator kills,
uses `engine.kill_signals`, default `[2,9]` (INT, KILL), five monotonic seconds
between rungs (DL-462). The list must end in KILL; escalation ends early when
no verified target remains. `dsl41 sendevent KILLJOB -J job -k 9 --socket PATH`
overrides one command and its causal kills, never unrelated time-half kills.
The wrapper's target is the command's group: it ends the list early once the
group has no live member. A list holds at most 64 signals (DL-576).
The engine sends no signal to a command (DL-576). Once the whole spec line
reached the kernel, an admitted SEND_SIGNAL writes one `signal` line with its
list and nothing else follows (DL-586), and a KILLJOB writes one `kill` line with its list on the
wrapper's pipe and leaves the pipe open; every other stop closes the pipe,
and the wrapper sends TERM, the command grace, then KILL. A line is one write
smaller than PIPE_BUF; a write that fails, the wrapper gone, is one line in
the engine's log and the pipe is closed. The wrapper signals the command's
group, observes the deaths and durably records the outcome like any other
completion. A stop or a cancel before the whole spec line reached the
kernel SIGKILLs the wrapper, which has launched nothing (DL-359, DL-575).
The engine then waits for the wrapper's exit and nothing else: no timer ends
a stopping attempt. A wrapper stuck before its command starts, or a command
that survives its KILL, holds the attempt in STOPPING, which `status` shows
with the time its stop began. The drain then ends at its deadline and records
an unclean shutdown. The engine exits after that and its teardown, which
cancels each attempt's task and waits up to `grace_term_s` + 5 seconds for a
wrapper still running before it leaves it. When the unit's stop command
outlasts `TimeoutStopSec`, systemd ends the control group: SIGTERM, then
SIGKILL after the same interval.
No spawn is detached from the engine, so no separate cancellation rule exists
for one (DL-424; DL-359).
Stream paths resolve before profile execution (DL-447). The resolver
substitutes `$VAR` and `${VAR}` once and literally, with no recursive,
shell, glob or tilde expansion. Relative paths anchor at dispatch cwd.
Dispatch records and snapshots retain the first dispatch sequence S,
the explicit environment overlay, referenced inherited values and the
absolute stream paths before launch. Replay reads these values without
expansion. Status and tail use the current run's latest dispatched
attempt's stored paths, including after completion. Before dispatch,
their paths are null.

The job environment preserves `DSL41_*` invocation values and adds
`AUTO_JOB_NAME` and `AUTORUN=S-N` under
[SEM-08](autosys-semantics.md#sem-08--global-variables-v).
`RuntimeProfile.job_env` captures the main config's `[engine.job_env]`
literal string map, default empty. Names use `[A-Za-z_][A-Za-z0-9_]*`.
NULs and overrides of `DSL41_*`, `AUTO_JOB_NAME` or `AUTORUN` refuse.
The four instance variables listed in SEM-08 come exclusively from
this map. Other variables except `DSL41_SOCKET` inherit startup values, then the map and
generated invocation values override them. Replacements use the current
applied settings and resolve anew while preserving S and scheduled identity.
An empty map is omitted from canonical profiles and hashes (DL-447).
`job_env` is excluded from job-definition hashes but retained in the
token-bound runtime revision. An environment-only update advances that
revision while boxes run and stops nothing. Running attempts retain their
recorded environment; later dispatches and replacements use the new map.
`kill_signals` is also excluded from job-definition hashes. A policy-only
update stops nothing, including while boxes run. Later kill effects take
the new list; a `kill` line already written keeps its list.
The provenance and selection stay in memory, outside events and snapshots.
A restart's start-up function uses TERM, the grace and KILL, and resumes no
selected rung (DL-462, DL-580).
The engine captures cwd once at start, so a later deleted cwd does not
change path anchoring. Version-29 readers require valid dispatch data and S;
missing or damaged data refuses before recovery effects.
What state version 29 changed is in the
[compatibility matrix](protocol-evolution.md#1-the-matrix) (DL-576).

`DSL41_SOCKET` is the absolute path of the engine's own control socket
(DL-459). Rehearsals and engines without a socket omit it. An inherited
value is removed; the `job_env` reservation above applies. Stream-path
preflight has no symbolic socket value. A stream path referencing
`$DSL41_SOCKET` or `${DSL41_SOCKET}` therefore refuses startup, resume,
and update, even when an inherited value exists; reread reports the error
beside a diff (DL-463).

The names `__job_name`, `__machine`, `__run_machine`, `__box_name` and
`__max_exit_success` are reserved job attribute variables. `job_env` cannot set
them, and a stream path that names one refuses as `runtime-variable`, whatever
the settings.

When `std_out_file` / `std_err_file` are set, stdout/stderr append to
them by default. An unprefixed explicit output uses the applied
`engine.std_file_mode`, default `append`; `truncate` prepares it as `>`
does (DL-492). A leading `>` truncates or creates a regular file before
each launch; `>>` appends (DL-460).
The path must immediately follow the prefix. The engine strips the prefix
before variable expansion and stores the resolved path in the dispatch.
Expanded values remain literal. Use `./>name` or an absolute path to name
a file whose name starts with `>` literally. Output prefixes on
`std_in_file` refuse. Unset outputs always append to
`<run_root>/logs/<job>.<run_number>.{out,err}`, regardless of the default mode.

The engine prepares truncating explicit outputs after dispatch commits and before wrapper
launch. It uses a nonblocking open, truncates only regular files, and closes
the descriptor. If opening fails, or the target is nonregular, the engine
leaves it to the wrapper's ordinary open behavior. This includes `/dev/null`;
a FIFO can still wait for a reader in the wrapper. Preparation errors after
a successful open prevent launch and report spawn failure.
New files use mode `0600` before umask; existing permissions stay.
The wrapper opens all three streams before starting the shell. It opens
outputs for append, after any adapter preparation (DL-492).

A replacement attempt of the same run applies the selected truncation again. Replay alone
does not touch output files or reinterpret stored paths. An already aborted
launch skips preparation. A stop during wrapper creation or a later launch
failure can leave the output truncated, as a shell stopped after redirection
can. Preparation is not rolled back if the other stream fails.

Whether the engine
unescapes `\:` inside command/std_* values is the DL-39 [?]. Verbatim
carry applies here too. There is no timeout logic (term_run_time is the
oracle's timer). A live CMD job retries failing natural exits up to `n_retrys`,
inside the same live run (DL-485). Intermediate failures feed nothing to the
oracle. Signal deaths and spawn failures do not retry. Play and rehearse do not retry.

**FileWatcherAdapter** (FW): polls every `watch_interval` seconds until a file meets
`watch_file_min_size` (unset or zero means existence). An omitted interval uses revisioned
`engine.fw_default_interval_s`, a positive integer defaulting to 60 [?] (DL-469).
A default-only update changes no job-definition hash and stops no watch. An in-flight
watch keeps its interval until it ends or the engine restarts. A resumed or new watch
uses the applied default. Explicit job intervals take precedence. No interval is added
to persisted watch evidence.
An exact path needs two consecutive qualifying polls at the same size.
A final-component `*` or `?` pattern needs any one matching pathname to have
unchanged device, inode, size, mtime_ns and ctime_ns across two polls (DL-461).
An attempt with sampled evidence keeps five-field stability for the rest of that attempt
(DL-467). Evidence belongs to one attempt, and an attempt to one definition: a watch an update
changed since its attempt's dispatch is replaced where it is taken up, by a new attempt of the
same run with its own spool, `runs/<job>.<run>/<n>/`, and an empty log; attempt one keeps
`runs/<job>.<run>/` (DL-566).
Streaks are independent per pathname and file identity. Replacement or disappearance
resets that pathname's streak. Directory wildcards and recursion are unsupported.
Bourne hidden-file rules apply: a leading dot must be explicit; `.` and `..` never match.
A non-UTF-8 match is ignored with one warning per name per watch run.
The warning is given again after an engine restart resumes the watch.

`fw-existence=stable` is the default (DL-258). With no positive minimum size,
`fw-existence=immediate` completes if the run's original first poll qualifies: attempt one's.
A replacement always needs two stable polls (DL-566).
A file that arrives later needs two stable polls in either mode.
A positive minimum size always needs two stable polls. The adapter completes with exit 0.

**Its progress is evidence, not memory** (DL-129; §7). The dispatch spool holds
an append-only `watch.jsonl`: one `start`, then one line per poll, fsynced,
including empty and unchanged observations. Exact paths write scalar `poll` lines
until the attempt has sampled evidence. Wildcards and previously sampled attempts write
`sample` lines with plain pathname strings and the five metadata fields (DL-467).
The line lands before progress moves or completion is emitted.
`next_poll_at` is `start.at` before the first observation, then the last observation's
`at + interval`. A torn final line truncates on open. Resume appends no second `start`.
An incomplete legacy wildcard log retains its scalar prefix and original poll count,
then starts pathname streaks from new samples. It never reopens the immediate window.
The [FW evidence contract](protocol-evolution.md#1-the-matrix) defines compatibility.

**FakeAdapter** (tests, rehearse): scripted `(job, run_number) →
(duration, exit_code)`, with instant success as the default. Scenario
files reuse the event-script shapes that the oracle trace tests already
use.

Execution identity: jobs run as the invoking user. `owner` set to a
different user is a preflight ERROR (the runner does not setuid). `machine` must be
local (§8).

## 6a. Process lifecycle tiers (DL-41a)

Unix gives exactly one `wait()` observation of a child's exit status. If
the observer is down when the child dies, init reaps the child, and the
status is gone forever. No tagging scheme recovers it. The fix is
structural: a process that cannot miss the observation writes it to a
durable location. Prior art: containerd-shim, Slurm's slurmstepd, and
HTCondor's starter. Every serious scheduler keeps a small local process
that reaps and reports after the control daemon disconnects. The tiers,
outermost first, are Tier 2 and Tier 0; there is no Tier 1 (DL-424):

**Tier 2 — init-system backstop** (deployment note, not code): run the
runner under systemd (Linux) / launchd (macOS). On Linux the unit's
cgroup contains the whole estate; containment of one run is its process
group, and the escapee that leaves it is a stated limit (DL-403, below).

**Tier 1 — supervisor** is not part of the design: there is no supervisor process,
socket, lease or verb (DL-424; DL-129, DL-150, DL-289, DL-396).

The engine socket (§10) has no lease: the single-writer loop serializes
sendevent (DL-42).

**Tier 0 — per-attempt wrapper** (the correctness tier, always present). This
tier is a dumb stdlib-only shim (`runner_wrapper.py`, no
third-party imports). The engine runs it BY FILE PATH, never as
`python -m`: `-m` would import the `dsl41` package first and drag
third-party imports into the recorder. The shim is parent-agnostic (DL-41a).
Its import boundary is stdlib-only sibling modules by top-level name:
`runner_procid` (DL-42, DL-72). It imports nothing through the dsl41
package, and a test pins the import set.
The wrapper's stdin is its one channel (DL-575). Its first line is the
spec; after it the pipe is the lifeline, which carries `signal` and `kill`
lines, and its EOF is the third input (wrapper protocol §2).
Duties:

1. `setsid()` — its own session. The command is spawned into its **own
   pgid, separate from the wrapper's** (`process_group=0` at spawn).
   This separation is load-bearing: `kill(-pgid, SIGKILL)` signals every
   member, and a wrapper inside the group dies *before it writes the
   record*. The wrapper stays outside the group that it signals.
2. Durably write `runs/<job>.<run_number>/<ordinal>/spawn.json`: a schema `version`,
   run_id, job, run_number, wrapper pid + start-time, command pid,
   command pgid, command start-time, started_at, and
   **boot_id** (`kern.bootsessionuuid` /
   `/proc/sys/kernel/random/boot_id`). A reboot recycles the whole
   (pid, start-time) identity space, so a boot_id is evidence of the boot the
   attempt ran in; no liveness check or signal reads it (DL-580). Durable-write sequence
   for every record: temp file in the same directory, `fsync(file)`,
   `rename`, `fsync(directory)`. The runs dir itself is fsynced at
   creation. The run directory must be a **local** filesystem.
   Rename-over-NFS has ambiguous crash semantics.
3. Spawn the command with the `DSL41_RUN` env tag (base64url JSON:
   run_id, job, run_number, boot_id). The tag is **forensics, not
   correctness**: macOS `KERN_PROCARGS2` omits env for restricted
   (platform/code-signed) targets like `/bin/sh` (XNU source), and Linux `/proc/pid/environ` is ptrace-gated. The
   identity spawn.json records is the **(pid, start-time)** tuple
   (`ps -o lstart=` / `/proc/<pid>/stat` starttime, ±2s tolerance
   on macOS's 1-second resolution), for display and history. The engine
   signals no pid it names: the wrapper signals its command, and the
   engine's two scans read the marker (DL-576, DL-580). A zombie (exited,
   not yet reaped) is no live process, although its token still matches
   (DL-322).
4. Portable event loop: SIGCHLD self-pipe + `waitpid(WNOHANG)`, with
   `select` over {self-pipe, lifeline}. The self-pipe is also the
   interpreter's wakeup fd (`signal.set_wakeup_fd`), written at signal
   delivery. A Python handler runs only between bytecodes, so without it
   an exit just before the `select` call could leave the wrapper asleep
   while the lifeline is open. On every wakeup, whichever descriptor woke
   the `select`, **check for child exit, then read the lifeline**
   (DL-544). An exit seen with the lifeline still open at that read is the
   command's own: the engine outlived it. With the lifeline lost at that
   read, the exit belongs to the engine's loss (DL-503): under
   `KillMode=control-group` the unit's TERM may have ended the command
   before its wrapper acted. It is recorded as "parent lost", with the exit
   inside `observed`. An own exit that the engine's death follows before
   the lifeline read is recorded the same way. A restart that recorded no
   stop of the attempt reads it as `stopped{lifeline}`, and the
   interruption rule (§7) runs it again or holds its job; a record that
   lands while the engine takes a stop is that stop's, with the first cause
   the engine recorded (DL-576). A `signal` line read there sends its signals to the
   command's process, and the command runs on. A stop that arrived while
   the wrapper opened the job's files starts no command (DL-575).
5. On child exit with the lifeline open: observe with `waitid(WNOWAIT)` where available, durably
   write `status.json` — the same identity fields, an `outcome`, `ended_at`,
   and whichever of `exit_code` or `signal` applies — *then* reap. This
   order narrows the observe-to-record hole to a few syscalls. Both spool
   records are frozen field by field in `docs/wrapper-protocol.md` §3,
   which is the schema; this list is what each duty owes. The status
   file is the **authority**. The live reaping chain is only a
   notification that the file exists.
6. On a `kill` line or lifeline EOF: the EOF means the parent died, which
   includes `kill -9`, because the kernel closes fds regardless, or the
   engine closed it. Take an exit already there, checking once more when
   the check before the read saw none (DL-544). Else run the attempt's one
   stop sequence on the command pgid: the line's signals five seconds
   apart, or SIGTERM, grace, SIGKILL for the EOF. The leader stays unreaped
   throughout; after its exit the sequence ends as soon as the group has no
   live member (DL-575). Write `status.json` {terminated, cause: kill
   requested or parent lost, observed: the command's end}, then reap and
   exit. This behavior makes "engine death ⇒ jobs terminate AND are
   recorded" hold with no Linux-only mechanism (DL-357).

**Lifeline fd hygiene (invariant, tested):** the pipe's write end exists
in exactly one process — the parent. One write end that leaks into any
other process silently disables parent-loss detection for that wrapper.
Python's default non-inheritable fds enforce this rule: the pipe is the
wrapper's stdin, the wrapper moves it to a close-on-exec descriptor, and
every other child the engine starts closes it at exec (DL-575). Tests hold
it for this path (test_lifeline_write_end_leaks_nowhere,
test_sigkill_engine_midrun_then_resume).

**Containment honesty:** pgid kill does not catch `setsid`/double-fork
escapees (`sh -c 'daemon & '`), and nothing is looked for after an
attempt ended (DL-576): a helper a command leaves behind lives on with no
warning, and the job's next run can start beside it. On Linux the process
cookie (§7) finds an escapee that keeps its environment: the next engine
start ends it, and a lost wrapper's look KILLs it (DL-580). Vendor agents share this limitation, and
supervisord's group-stop flags are the same group kill. A per-run cgroup
would attribute such a helper to its run; it is a stated limit, not a
hardening to build (DL-403): the whole-estate stop under systemd kills the
unit's cgroup regardless, and a job that must end its own helpers ends them
itself. A `--scope` option is not built.

The crash matrix that remains after Tier 0: `kill -9` of a *wrapper*
alone and `-9` of the whole tree at once. A wrapper lost while the engine
runs, one that exits with no status and that the engine did not kill, has
its command found by the cookie: on Linux the engine reads the processes
carrying it twice, 50 ms apart, KILLs each one, and the attempt is
`unobservable` with cause `wrapper_lost`, or its stop's (DL-576). Off Linux
nothing is looked for. Both cases are sabotage-grade and are reported
truthfully, not guessed.

The adapter reads the spool through the one spool reader
([wrapper protocol §3](wrapper-protocol.md#3-spool-format-frozen), DL-582).
A `status.json` it refuses is one line in the log, and the attempt then
takes the lost wrapper's path above. A time field that is missing or not
a timestamp is dropped with one line in the log, and the outcome stands:
exit 0 with a damaged `ended_at` is judged by the job's success codes, and
its end is the journal's time.

## 7. Journal and recovery (E1: prod grade)

The durable engine record is `<run_root>/engine.db` (DL-424, DL-428).
`SqliteStore` holds `journal`, `configs`, `snapshots` and `meta` tables,
and the `transitions` tables and the history index below (DL-536, DL-539).
It commits each append with SQLite `synchronous=FULL`; macOS also enables
`fullfsync`. The wrapper spool and FW evidence log remain separate evidence
(§6, §6a). A root with `journal.jsonl` or `wal/` but no store refuses.
Periods, seals, lineage anchors and catalog bundles are outside this design
(DL-424); the store carries the catalog and its interpretation.

Record kinds (`runner_journal.KINDS`):

| Kind | Durable fact |
| --- | --- |
| `input` | An admission's index, time, request id and fingerprint; an event also carries its kind, payload and source ∈ {scheduler, adapter, control, reconcile}. A verbless input is a time observation. External requests carry `expect` and `claimed_actor` where supplied. |
| `decision` | The admission's verdict, fingerprint and moved revisions. Input and decision commit in one transaction. |
| `dispatch` | An attempt's launch intent: job, run number, uuid4 `attempt`, ordinal, spool, invocation environment and start time. The opening run also records its configuration `rev` (DL-432). |
| `dispatch_pending` | A decided start awaiting dispatch, or its discharge. |
| `outcome` | An attempt's `natural`, `spawn_failed`, `stopped` or `unobservable` end and its evidence. |
| `follow_up` | The plan committed with an outcome, and each step's done mark committed with its effect. |
| `drop` | A scheduler tick missed across downtime, in a record written before state 30 (E9, DL-45). State 30 writes none: the RESUME's decision settles such slots (DL-591). |
| `preflight` | The WARN items the engine starts under. |
| `config` | An update intent or an applied configuration revision. |
| `engine` | Started, draining, clean or unclean shutdown, shutdown during startup, interrupted drain, or snapshot. |

`segment` and `advance` are wire projections, not store kinds: `subscribe`
projects an applied configuration as `segment` and a verbless input as
`advance`. [Control-protocol §5](control-protocol.md#5-streaming-verb-subscribe) owns the
wire shapes. The store sequence and admission index are different counters.
An unknown store kind refuses by name. The event alphabet is also strict
(DL-158); an unknown event cannot disappear from replay.

**Prepare, commit, install** (DL-584). An append has three parts. The
prepare takes the records in order, each over what the records before it in
the batch leave: the record's check, the open table's fold, the position's
fold, the wire projection and its encoded size, the history index row, and
these readers of the replay and the restart: an input as its attempt and the
event its kind names, a decision as its result with its fingerprint and the
index and request of its input in the same append, a dispatch's run id, a
segment's rev, instant and `woken` and `seeded` names, and an update intent's
stop entries. A record whose content fails one refuses the whole batch
(`AppendRefused`): nothing is written, the store's sequence does not move,
and the open table, the position and the feeds are as they were. The
refusal names the record, its place in the batch, the seq it would have
taken and the step. It is an append fault and sets the failure latch
(DL-563); any other exception leaves the append as it is. The commit is the
store's one transaction. The install assigns what the prepare computed and
fans the wire records out. Nothing in it reads a record's content; a
subscriber's statechart error is the one fault it can meet.

**Commit before effect.** The engine validates on a fork, applies to the live
oracle, then commits input and decision before answering or dispatching effects.
Each launch has its own durable `dispatch` before its task exists
(DL-425, DL-428). A decided start remains `dispatch_pending` until represented
by a dispatch or its discharge. Snapshots cannot lose that start.
An outcome commits with its follow-up plan. A plan step commits its done
mark with its effect. Exact request-id retries read the retained decision;
pruning its record ends that retry horizon.

**Runs and attempts.** A run is the oracle's `(job, run_number)`.
A run can have several command attempts through interruption or a failing
exit retry (DL-424, DL-426, DL-429, DL-485). Each attempt has its own uuid4 `run_id`, ordinal and spool:
`runs/<job>.<run_number>/<ordinal>/`. A job name is therefore one directory
component: lowering refuses a name with `/` or NUL, and the names `.` and `..`,
for every job type (DL-494). The invocation variables
`DSL41_JOB`, `DSL41_RUN_NUMBER` and `DSL41_SCHEDULED_AT` remain stable across
replacement attempts. `DSL41_ATTEMPT` and `DSL41_COOKIE` identify the attempt.
A CMD's own SEM-09 verdict decides which natural exits fail (§6, DL-485).
Run history uses the first retained attempt's readable spool start and the
latest attempt's spool end; without the first spool, both times use the latest.
A row on journal times starts at the run's first dispatch.

The interruption rule chooses one plan from the committed outcome:

- `complete`: feed a natural completion with no retry due, or a spawn failure, to the oracle.
- `none`: preserve the oracle's own end, including an oracle kill; also
  applies when the job left the catalog or the current run is different.
- `hold`: feed FAILURE `interrupted` with ON_HOLD in the same transition
  for a job marked in `non-idempotent.toml`, a quarantined attempt, or the
  interrupted attempt numbered at least `5 + n_retrys` (DL-485). Evidence names
  the reason and any signal, exit code or limit. FORCE_STARTJOB clears
  the hold (DL-243).
- `rerun`: dispatch the next attempt of the same live run. The oracle
  receives no completion, so interruption or a retried failure triggers no condition or
  box failure.

A schedule halt changes a newly chosen `rerun` to `complete`. The completion
feeds the recorded result of the attempt. An unreadable result becomes FAILURE
`interrupted`. The existing hold rule keeps its own conditions and evidence.

The admission that authorizes an oracle stop also records the exact open attempt
and its first stop. The engine delivers the effect after commit. A recovered
terminal outcome remains owed while a later limit or parent stop is handled.
An owed replacement can be superseded by a logical run end. A schedule fault
withholds a replacement's dispatch while its original plan remains open.
Already admitted starts keep their existing delivery and observation rules.

The applied catalog when the plan is chosen supplies `n_retrys`; no maximum
is remembered. A run has at most `5 + max n_retrys applied` attempts, never
more than 25, including across updates (DL-485).

A job's next dispatch waits until its previous attempt settles: its wrapper
has exited, its record was read, and its plan is done. Nothing is looked for
after an attempt ended, and a later run is not kept back by what an earlier
one left (DL-576).

**Snapshots and retention.** At applied boundaries the engine snapshots
its oracle, scheduler position, configuration rev, open attempts, pending
starts, unfinished plans and retained run history (DL-428). The engine uses
a configurable snapshot interval (`engine.toml`); shutdown also snapshots. Journal retention is
90 days by default. Pruning stays behind the latest snapshot and the floor
required by open work. A cursor below the floor receives a gap marker.
After each snapshot the engine runs three store operations (DL-543).
`prune_snapshots` deletes every snapshot but the latest two, in its own
transaction. `prune_bound` reads the bound: the least of the floor, the
latest snapshot's seq and the first seq inside the retention window.
`prune_step` deletes at most `PRUNE_STEP` (2000) of the oldest journal rows
below it, with their derived rows and coverage, in one transaction.
`PRUNE_STEP` counts journal rows; their derived rows go with them and are
not counted. A step with no journal row below its bound writes nothing.
The kept rows are one unbroken range after every step. Each step first
proves the run root's lock (S6b). When rows below the bound remain, the
loop owes more steps against that bound, with no new snapshot. It takes an
owed step only when nothing is due, at an applied boundary, not recovering
and not in the stop drain, and it yields to every other task before and
after the step. So no ready task waits behind two steps, and an idle
engine drains its backlog without spinning. An input due when the loop
chooses its work goes before the step; one that becomes due during the
step's own first yield is applied after that one step. A snapshot
that falls due meanwhile takes its own step against its own bound.
Shutdown's snapshot takes one step; a restart forgets the backlog, and its
next snapshot prunes on. A step answers the highest decision index it
deleted, and the decision cache is evicted below the next index, without
reading the retained journal.
`journal` and `runs` restore the latest snapshot before folding the tail;
a run that starts before the retained anchor is `partial`. Missing end
evidence yields the reader marker `UNKNOWN`, never an invented oracle
status. Each run is read under its opening configuration revision (DL-432)
where the records hold it; a run whose opening rev none of them holds is a
marked row (DL-555, **Run history** below).
On a replay from a snapshot, a run that opens after the snapshot is read
under the rev in force at its opening: the snapshot's `config_rev`, then the
`CONFIG` marks after it. A retained `config applied` record older than the
snapshot sets no run's rev (DL-549).
Emitted events remain derived from inputs and are not stored.

**Run root files** (DL-557). The files the engine writes under the run root
follow the journal's retention. An entry under `runs/`, `logs/` or `plans/`
is removed when it is older, by a day, than the oldest row the live store
keeps. `retention_days`, the open floor and the archive move that row; the
files have no setting of their own. A run is `runs/<job>.<run>/` with
everything in it, plus `logs/<job>.<run>.out` and `.err`, judged together by
the newest mtime among them. A plan is `plans/<token>/`, judged by its
`plan.json`, or by the directory when it has none. The horizon of a delete
is the earlier of the first row's `at_utc` when the round began and the
first row's `at_utc` now, less 24 hours: row stamps are not monotone in seq,
and a retry appends to an old log. Never removed: a run that a pending
start, an open attempt or an unfinished follow-up names; the run of each
job's last dispatch; every plan from the start of a preparation to its
admission or refusal, and while an update stops its jobs. A name the engine
does not write (`<job>.<run>` read from the right, `.out` or `.err` for a
log, a 64-digit hex token for a plan) is left alone, and so is output a job
writes elsewhere. An entry that is a symbolic link, or a run with one, is not
the engine's: it is not listed, judged, removed or moved. A linked `runs/`,
`logs/` or `plans/` itself is still the engine's directory and is swept.

A round begins at the first snapshot after a start, and then at the first
snapshot at least 24 hours after the last round began; never in the stop
drain, and no snapshot is taken while recovering. A thread of its own lists
the three directories in pages of 1000 entries to the end, past entries it
cannot read, and hands the loop the entries older than the horizon. It opens
no store and writes nothing. The loop owes file steps as it owes prune
steps, and takes them when nothing else is due and no prune step is owed,
never both in one turn. Each step proves the run root's lock (S6b), drops
the entries the open records and the update keep at that moment, reads each
entry's age again against the horizon, and removes at most 100 entries, of
them at most one plan, since a plan holds every captured part. A new round
asks a worker still listing to stop and does not wait for it; shutdown waits
for it off the loop. A restart forgets what is owed; its first snapshot
lists again. A directory that fails while it is read counts as an error and
the listing goes on. A round that removed something or met an error writes
one line to standard error with its counts by kind and its first error,
also when the engine stops between its steps. No journal row, `status` field or
stored format records a round.

With `[engine] expired_dir` set, an expired entry is moved into that
directory, keeping its place and name: `<expired_dir>/runs/<job>.<run>/`,
`<expired_dir>/logs/<job>.<run>.out` and `.err`, and
`<expired_dir>/plans/<token>/`. A run's logs move before its directory. A
move never replaces. Every destination name of the entry is checked first,
both logs and the directory, whether or not the run has that part, and a
name already there moves nothing of it. A file is moved by `link` there and
`unlink` here, and `link` refuses a name that appeared after the check; a
directory is renamed, which cannot replace a directory that holds anything.
One `expired_dir` serves one run root, and `runs/`, `logs/`, `plans/` and
`expired_dir` must be on one file system for a move. A move that fails (the
directory is missing or not writable, it is on another file system, or a
name is already there) deletes nothing and counts as an error. One that
fails partway leaves what moved where it is and the rest in the run root;
the next round tries the rest, which moves once the archiver has taken what
moved. There is no copy. The engine makes the three subdirectories and
never reads or empties the directory: it is where a site's archiver takes
the entries from. The setting is a host setting, outside the run root with
links resolved, applied at a restart. Unset, it is no key in the launch
mapping or the captured config, so a root made before it compares equal.

The limits of this rule are known. A `dsl41 runs` read that a round
overtakes reads journal times for a run at the horizon. `status` can name
the log of a job removed long ago and added again, whose file is gone. A
process that holds a removed log open keeps its space until it closes it.
The first round on a root upgraded in place removes every finished run's
files older than the horizon; the archive holds neither attempt records nor
job output.

**Archive** (DL-545). With `archive_days` above 0 (550 by default), a row
retention prunes is copied first to a second SQLite file, `archive_path`
(default `<run_root>/archive.db`). Two rules hold:

1. Verified in this run. No live row is deleted until the archive worker,
   in this engine run, has written its copy, read it back and found it
   equal to the live rows. No "archived through" number is stored or
   trusted across a restart.
2. Two hands. The worker only adds to the archive and expires archive rows.
   Only the engine deletes live rows, through the prune step above.

The archive keeps two things apart. What it stores is keyed by content and
depends on nothing that can be wrong. Which line of history a row is on is
a label, computed when the archive is read, as good as the live store's
history list, and it can say "line not known". Nothing is forked, set
aside or stopped because rows differ: a live store put back to an older
copy needs no step for the archive.

- A journal row is keyed by root, seq and a SHA-256 digest of its fields:
  timestamp, kind, actor, request id and payload bytes, each
  length-prefixed, NULL distinct from empty text. The same seq with other
  bytes is another row. Two lines with the same bytes at a seq share one
  row.
- A derived set is the complete set of one seq's rows in one derived table:
  `transitions`, `job_runs` (run openings) or `job_records` (record
  owners). It is keyed by root, table, seq and a digest of its rows in
  numeric key order, and stored only where the live coverage claims the seq
  complete. A complete empty set is a constant in the observation, not
  rows. Two sets that differ at one seq, from two lines, are both evidence.
- A configuration is keyed by root, rev and the live store's digest, with
  its bytes. The worker reads it in the same live snapshot as the batch and
  checks the bytes against the digest.
- An observation records one seq of a batch: the history of the live list
  the seq lay under (none for a seq before every history), the journal row,
  the set of each derived table or no claim, and, for a `config applied`
  record, the rev it names with the digest the live store held for it, or
  that the live store holds no such rev. An observation is never changed.
  A batch inserts its observation unless an identical one is stored, so an
  earlier one that claims less stays beside it.
- Lineage. In every batch, and in a round with nothing to copy, the worker
  records the live store's history list (DL-536) as it is, ties in the
  live order and empty histories kept, with its last seq. A list that
  extends the newest stored one (the same entries, more at the end)
  replaces it in place. Any other list is a new version: the line changed
  under the archive, by a restore or by a history given afterwards to a
  start that had recorded none. Earlier versions are kept.
- Coverage records which journal seqs of the root are `covered`, `never
  received` (pruned before this file saw them) or `expired`.

The current line is computed when the archive is read. The newest list
gives each seq up to its last seq the history that holds it: of the
histories that begin at or before the seq, the last in the list's order;
none for a seq before every history. An observation counts unless another
of the same seq, history and journal row is equal wherever it makes a
claim. A seq's state is decided in this order. It is `not archived` when
no observation under its history counts (for a seq no history holds, no
observation with no history), whether or not a history holds it. It is
`line not known` when no history holds it or several observations count.
It is `on line` when exactly one counts. Above the last seq nothing is on
the current line. The views of [deploy.md](deploy.md#keep-the-archive)
show the current line and mark the seqs that are not known. No join
crosses one: a dispatch is joined to its outcome only when neither they
nor any seq between them is not known. A configuration is bound to its
observation, so it shows at any seq, marked. Other views show every row
with its history.

**Image and verification.** The worker turns each batch, and a round with
nothing to copy, into one value before the transaction's first write, its
image: the journal rows, sets, configurations and observations, the
coverage, the history list and its last seq, and the time each item holds
(a new item takes the time now as `archived_at`). One transaction writes
what the archive lacks, reads the image back by key, compares the two whole
and commits. A connection opened after the commit reads it again and
compares again. Only that makes a report. The image is what a reader relies
on and what authorizes a prune. It is a check that the copy is right, not a
guard against a database that writes other than it is told: a list's
`recorded_at`, a row id, or a row another writer added are not in it.

Each stored item the batch names is checked when the batch reads it. A row,
set or configuration whose bytes do not give its digest stops the worker,
naming the item and both digests; so does stored text that cannot be read,
or a set with rows and no header. Nothing is repaired: a mismatch cannot
tell a damaged key from a damaged body. Damage is found when the item is
next read for a batch; there is no background scrub.

The worker is one thread per engine run (`runner_archive.py`), with its own
read-only connection to the live store and the only writing connection to
the archive. It starts at the first snapshot round. With the archive on, a
snapshot round runs `prune_snapshots`, reads `prune_bound` and asks the
worker for a round with that bound as its target; it takes no step itself.
The stop's own snapshot asks for no round. Each round opens the archive,
holds its lock from the open to the close, and closes it at the round's
end. It works in order:

- Copy and verify. From the live store's first seq to the target, in
  batches of at most `PRUNE_STEP` journal rows, the worker reads a live
  snapshot: the rows, their derived rows over the seqs each table's
  coverage claims, the live configurations, the history list and the last
  seq. It writes and verifies the batch's image, then reports the round's
  verified range so far, from the first seq of its first batch. The bytes
  of a configuration this run stored and read back in this file are not
  read again. The round's last read has nothing to copy and records the list
  and the last seq. A batch is bounded by journal rows only, as a prune
  step is.
- Expire. A journal row variant goes when it was archived more than the
  current `archive_days` ago and its seq is below the live store's first
  seq read then, at most `PRUNE_STEP` variants a transaction, with its
  observations. A derived set or a history goes when nothing refers to it;
  a history stays while a kept list names it. A configuration goes when it
  was archived more than `archive_days` ago, the live store no longer holds
  that rev with that digest, and no observation refers to it. Seqs with no
  row left are recorded as `expired`. The newest list, its last seq and
  the recorded gaps never expire. No engine expires another root's rows:
  an operator removes a retired root's rows (docs/deploy.md).
- Compact, after a round that expired something and while no stop is
  asked: `PRAGMA incremental_vacuum` read to its end, `PRAGMA optimize`,
  and a TRUNCATE checkpoint, which does nothing while a reader holds the
  log.
- Complete. Only then does the worker report the round complete, with the
  count of the root's histories and the newest list's last seq.

**Stops.** Any failure stops the round with its reason: a file the engine
cannot use, live bytes it cannot store (text that is not UTF-8, or a
configuration that does not match its digest), a damaged item, an image
that does not read back, or an SQLite, disk or permission error. A
failure inside a transaction rolls it back. The worker closes the archive
and gives the lock back. A round stopped while it copies expires nothing.
One stopped during expiry keeps the expiry transactions that committed
before the stop and compacts nothing. A stopped round completes nothing.
Each later round opens the configured path again, so a removed
cause ends the stop.

A report reaches the loop through `call_soon_threadsafe`. The loop ignores a
report of an older round, and one that comes after its stop began. A
`stopped` report clears what this run verified and what is owed. A verified
range owes steps up to one past its last seq, never past the round's bound,
and only when it begins at or below the live store's first seq as the loop
reads it then. A range that begins above it owes nothing and stops the
archive, since rows below it are not verified. The loop's owed step then
deletes as above. Nothing else deletes journal rows. The engine writes one
line to its output when the archive stops, with the reason, and one when it
works again, after a round that completed; not one a round. Shutdown asks
the worker to stop and waits for it up to five seconds. A worker that
outlives the wait stops after its batch, which only adds copies, and its
reports are ignored.

The lock is an advisory `flock` on the sidecar `<path>.lock` beside the
database's resolved path, so two symbolic names of one file take one lock.
A round that cannot take it is stopped with "another engine holds the
archive, or an operator holds its lock". Under the lock, before SQLite
opens it, a file that is not a regular file, or has more than one hard
link, is refused, and an absent file is created exclusively, mode 0600.
Local file systems only.

A writer creates an archive only where no file exists or the file is empty.
It opens an existing one only when its `meta` names the layout
`dsl41-archive-content-2`; any other file is refused, naming the layout it
has, and is not written to. No step from another layout exists. An
existing file whose mode, or whose `-wal` or `-shm`'s mode, lets group or
others read or write it is refused with the reason. A file the engine
creates is mode 0600, so its `-wal` and `-shm` are 0600 too. It is in WAL
mode with `synchronous=FULL` (and `fullfsync` on macOS), with
`auto_vacuum=INCREMENTAL` set before any table exists. Every table is keyed
by `root_id` first:

| Table | Rows |
| --- | --- |
| `meta` | `layout`, the layout's name. |
| `roots` | One per root: `state_version`, `estate_name` and `created_at` from the live `meta`, and `first_archived_at`. |
| `records` | The journal row as it was: `seq`, `digest`, `at_utc`, `kind`, `actor`, `request_id`, the payload's bytes verbatim as `TEXT`, and `archived_at`. Key `(root_id, seq, digest)`; no unique key on `request_id`. |
| `sets` | One non-empty derived set: `table_name`, `seq`, `digest` and `size`, the count of its rows. |
| `transitions`, `job_runs` | A set's rows, keyed by the set's `(root_id, seq, digest)` and `n`, with the live columns; a trace entry as `TEXT`. |
| `job_records` | A set's one row, keyed by the set's `(root_id, seq, digest)`, with the live columns. |
| `configs` | `(root_id, rev, digest)`, the configuration as `TEXT` and `archived_at`. |
| `histories` | The live store's history names, each with an id local to this file. |
| `lists`, `list_entries` | Each version of the history list: `recorded_at` and `last_seq`; per entry its `position`, history and `first_seq`. |
| `observations` | `seq`, history, `record_digest`, one set digest per derived table (NULL for no claim, an empty value for a complete empty set), and `config_rev`, `config_digest` and `config_binding`. |
| `coverage` | `(root_id, first_seq, last_seq, state)` for journal seqs; the state is `covered`, `never received` or `expired`. |

The reading views are plain SQL in the file; deploy.md lists them. With
`archive_days` 0 there is no worker, no file, and pruning is as above.
`runner_archive.py` is outside the 100% branch-coverage gate list for now;
its stop and rollback arms have tests of their own
(`tests/test_archive.py`). Only `dsl41 run` arms the worker
(`runner_startup.arm_archive`), for a new root and for a restart, legacy or
main config. An engine built any other way, as tests and drills build one,
prunes without an archive; with a store file and `archive_days` above 0 its
`status` says `off` with that reason.

**Transition rows** (DL-536). Each trace entry the oracle appends while an
admission applies, its time half included, commits with that admission's
`input` record, in the transaction of the input and its decision. An
update's `CONFIG` mark commits with its `config applied` record and reaches
the in-memory trace only once that record is durable. A row's key
is `(seq, n)`: the record's journal seq and the entry's ordinal in it. The
row keeps the whole entry as canonical bytes, so it holds every value the
journal holds, with `job` and `transition` as indexed filter columns. A
failure on a row rolls back the records with it and ends the engine, as any
append failure does. The legacy trace's `RESTART` mark has no record and is
not stored. Nothing the engine decides reads these rows: duplicate
detection, dispatch identity, restart decisions, snapshots and retention
keep their sources, and the in-memory trace, `trace` and `subscribe` are
unchanged.

`transitions_coverage` names the seq intervals whose rows are complete, and
the gaps the start recorded over records this build did not commit. Every append extends it, rows or none. A
seq it does not name as covered has no claim. A prune step removes the rows
below the journal's new first seq and trims the coverage there,
in its transaction. Nothing replays records to fill rows: a row exists
because this build committed it. Each engine start, after restart
validation and never on the validate-only path, runs three steps
(`runner_transitions.begin`). First, it records the start's history in
`transitions_history`: a restored copy forgets the histories it never saw,
so a reader's cursor from the abandoned future reads as stale
(control-protocol §4 `transitions`). This step is required. It runs before
the start appends any record, the `shutdown_during_startup` of a failed
restart included, so every record lies under the history of the start that
wrote it. The journal refuses an append until the row is committed. A
start that cannot commit the row appends no record. It prints one
diagnostic line, `dsl41: ERROR: <store>: begin the history: <error>; ...`,
and then the store's error propagates as an append error at the start
does, with its traceback: the engine exits 1 and the lock is released
(DL-553). On a fresh root that leaves a store with no record, which the
next start refuses (DL-504). A restart that commits the row and dies
before any record leaves a history that holds no seq: the next start's
history begins at the same seq and, listed after it, holds the seqs from
there. A first start that dies so leaves no record, and the next start
meets the same DL-504 refusal.
The other two steps tidy the rows and run each on its own. First, on a root
written before DL-553, an earlier start whose own history row could not be
written gets one if its `engine started` record is retained. The row begins
just after the retained `engine started` that precedes it, so it can take
in the tail of the start before. A start that died before writing its
`engine started`, or whose record was pruned, cannot be found and gets no
row. Last, it drops rows and coverage
outside the retained records and records a gap over every retained
interval the table does not name: a root older than the table, or records
an earlier build appended. Coverage therefore starts at the first record
this build commits. An ordinary restart's tail is covered already, since
its rows committed with their records. If a tidying step raises, the start
goes on and reports it in one line, and `transitions` declines for that run
with the reason, which `status` shows too; rows keep being committed with
their records, and the next start runs the steps again. The steps write
nothing but these tables, so what the restart decides, the live oracle and
the journal are as they would be without them.

**History index** (DL-539). Two tables say where each run opened and which
records belong to which run, so a read of a job's past runs can fold one
page of runs. `job_runs` has one row for each status entry, a transition
`old->new`, that carries a run number, keyed `(seq, n)` as its
`transitions` row and committed with it, with the job, the run number and
the configuration rev the engine ran at that commit. START_REFUSED carries
the current run's number and opens no row. `job_records` has one row,
keyed by seq, for each `dispatch`, `outcome`, STATUS `input` and that
input's `decision`, with the job and the run number the record names; an
outcome names the run of the attempt it ends. A run number counts as the
run-history fold reads it, an integer, a boolean as its value, and only
within SQLite's signed 64-bit integers. A STATUS input with no run number,
an operator's `CHANGE_STATUS`, or with any other value, has none. A STATUS
input with no string job, and its decision, belong to no job's history and
have no row. No other record is indexed. Neither table has a
unique key on the job and run number, so an index row never fails a commit
the records alone would pass. `history_coverage` follows the rules of
`transitions_coverage`: every append extends it, a covered seq claims the
rows of every record there that names a job, a seq it does not name as
covered has no claim, a prune step trims both tables and the coverage in its
transaction, and nothing fills rows for records an earlier build wrote. A
build that commits `transitions` rows but no index leaves its appends a
gap here. Each start settles the index after the steps above, on its own
(`runner_transitions.settle_history`): it drops rows and coverage outside
the retained records and records a gap over every retained interval the
coverage does not name. If that raises, the start goes on and says so in
one line, and `status` carries `history_unavailable` with the reason.
Nothing the engine decides reads these tables. The `history` query reads
them (control-protocol §4 `history`, DL-540).

**Run history.** `dsl41 runs` is an offline projection, not a new record
kind (DL-113). The row is `{job, run_number, catalog_hash, job_hash, started_at,
ended_at, duration_s, status, exit_code, started_by, run_dir,
box_name, clock_source, fidelity, undecided, definition_unknown}` (DL-113,
DL-136, DL-141, DL-555).
`clock_source` says whether the timing came from the wrapper's spool or
fell back to the store. `fidelity` says how much of the row could be
established: `full`, `records_only` or `partial`. A run that begins before
the retained snapshot is `partial`; missing retained end evidence yields
`UNKNOWN`, a reader marker, never an oracle status (DL-428).
`undecided` marks a completion with no decision that a records-only fold
cannot re-decide. It does not decide the row: the earlier durable verdict
or pre-completion status stands. A full-fidelity replay uses the recovered
verdict (DL-156).

A run's rev is recorded where it opens, never derived (DL-427, DL-432).
`runs` reads a run's window where the store records it (DL-555). The history
index holds each opening with its rev, and `transitions` the trace entries;
both survive a prune. A run whose opening they hold, in the stretch both
cover up to the store's last seq, takes its window from them: the opening's
rev and cause and the transitions that follow, as `history` builds it. Any
other run keeps the window of the replay and the snapshot; an opening the
index holds below a later gap still gives its rev. Each run gets one window
before any row is made. The reads of a root's store share one read
transaction; the spool is read after it.
Two openings of one run number in that stretch refuse the read, as
`history` declines the job, until retention drops them. On an
engine-written root the rows then equal the `history` rows except for the
spool's times and `clock_source`, `fidelity` for a run that began before
the snapshot, and the page-boundary STATUS (control-protocol §4 `history`).

Where none of them holds a rev for a retained dispatch's run, the run costs
one row, not the report. The row's
`definition_unknown` is `no_opening_rev`, and it carries nothing that needs
the definition: a null `catalog_hash`, `job_hash` and `box_name`. Its status
comes only from that run's own end: the later of an explicit applied status
and the trace's recorded close. A bare exit code gives no verdict, since
SEM-09 needs the definition, and the snapshot row's current status is not
the run's end: a box restart resets a finished member to INACTIVE with no
new run. With neither, the status is null. The job, run number, run
directory, times, `started_by` and the raw exit code are shown. `UNKNOWN`
keeps its meaning above. A box window with no rev has no row, since another
rev's type cannot say the job was a box; its members keep their own rows. A rev that is recorded and that the store holds no
configuration for is a broken reference and refuses the read.

An open run gets a row with a null `ended_at` and a null duration, never a
fabricated one. Every CMD and FW start gets a `dispatch` record, so a file
watch has a row like a command. A box's row comes from replay, as does a
leaf run that KILLJOB or a `term_run_time` kill ended. In the replayed
trace, a run opens at the status entry that carries its run number, and
an entry without one, such as an injected STARTING, opens no run
(DL-537).
A duration series breaks where the row's `job_hash` moved, falling back to
`catalog_hash` only when either row lacks a job hash; both ride on every
row in the JSON and CSV formats, so an external consumer can segment
either way. The table shows `catalog_hash` and marks a break where
`job_hash` moved, or where `catalog_hash` moved for a row without a job hash.
A row whose definition is not known shows `?` for its hash, box and unknown
status and takes no part in a break; the next known row is compared with
the last known one. JSON shows its nulls and CSV blank cells. `dsl41 runs`
writes one line on standard error for each such row, in every format,
naming the root, the job, the run and the reason, and exits 0. It exits 2
for a root it cannot read, a store whose first start wrote no configuration
among them, and for a malformed option such as `--since`. The `history`
query has no such row: its row keeps the shape above without
`definition_unknown`, and it declines a page whose fold reads a run under no
definition.
A start that produced no run is not a row: a dropped tick, a held job and
a refused command produce no run-history row. dsl41 emits these facts and
decides nothing about them: trends, thresholds and paging are the site's
monitoring (§12). Whether a migrated estate expects parity with the
vendor's own run-history surface is E22 (§15).

**Main config** (DL-437). `/etc/dsl41/dsl41.toml`, or an absolute
`--config`, selects the engine root, host settings, estate inputs,
interpretation and lint policy. Paths anchor at the config; ordinary globs
expand in sorted order. Recursive `**`, unreadable inputs, duplicate
selections and duplicate jobs refuse. JIL and `estate()` modules compile
as one catalog. `lint.refuse` is `none` (default), `error` or `warn` over
unignored findings; input, lowering and preflight errors remain hard.
First start and reread print errors and policy-blocked findings in full and count
the rest by code and severity, followed by the full-list command. Lint and rehearse
keep the full list; reread previews keep every finding (DL-483).
Restart counts captured `known-unsupported` warnings. Its pointer names findings
from files on disk, which may differ from the applied estate until an update.
Other preflight warnings print in full. Captured ignores apply without
lint refusal; journal warnings stay whole (DL-483).
`estate.toml` remains a test and rehearsal input. Rehearsal and engine
roots cannot equal or contain each other.

A main-config restart uses the last applied revision. Source, lint and
`engine.environment` edits stay pending. Host `as_machine`,
`machine_policy`, access policy, `expired_dir` (DL-557) and `engine.kill_signals` load from disk;
invalid values refuse with exit 2. The kill list affects later kills, including
on updated roots. Other legacy launch checks remain in force (DL-462).
Restart restores the applied v3 catalog, profile and job order without lowering
captured sources (DL-468). Captured JIL is parsed only for `spec` views; a scanner
refusal leaves those views unavailable and the stored estate running.
Placement and runtime-variable checks still apply (DL-437, DL-447).
It refuses an unknown `[engine]` key by name (DL-556). It has no legacy-root
conversion, and the pending-source scan blocks the loop.

**Configuration.** A `configs` row holds the catalog, `RuntimeProfile` and
non-idempotent marks. Main-config rows also hold captured source bytes and
mapping (DL-437). Reread and update require a main-config candidate. Reload plan
version 1, including an absent version, refuses as retired (DL-486), including
restart of an open update before writes or signals. `reread -S SOCKET` reads current
launch-config inputs and the engine stages the read; `update -S SOCKET NAME` applies the
staged read, and `update -S SOCKET --reread` prepares current inputs itself (DL-463, DL-569).
The engine prepares both candidates in a separate interpreter, `reread_worker.py`.
It terminates and reaps the worker on timeout or cancellation (DL-463). A failed
preparation carries the last 8192 bytes of the worker's error output (DL-475).
Reread's `preview.definition_changes` has a 1 MiB budget (`DIFFERENCE_BYTE_BUDGET`, DL-482).
An update whose prepared candidate equals the applied configuration (catalog hash,
job order, runtime profile, marks, captured bytes and mapping) and the live profile
admits nothing: no intent, revision, configuration record or stop. Its answer
carries `unchanged: {rev, catalog_hash}` (DL-478).
A kept job whose definition differs only in its `status:` line is seed-only: the plan
lists it in `unchanged` and in `seed_only` with both definition hashes, and the edit adds
no reason to stop, filter or mark it. A touched tree that holds it treats it as an
unchanged member. It applies as a new revision with the row untouched; `config applied`
lists it in `seed_only` for display (SEM-24, DL-533). Recovery checks each seed-only
entry by name and both hashes, as it checks a changed one. A restart's comparison of the
launched estate with the stored one still counts such an edit as a change.
Ordinary jobs keep the interruption rule:
stop, swap, then choose rerun/hold/none under the new catalog.
An update never restarts a box (DL-559). An update that changes box membership (a job
added, removed, moved to another box or retyped that is a BOX or has a box in either
catalog) is admitted only when nothing has to stop and every job of the touched trees is
quiet: its row is not QUE_WAIT, STARTING or RUNNING and the engine owns no process of it.
The touched trees are the top-level ancestor of each such job in each catalog that has
it, with all their descendants in either catalog. Otherwise the update is refused
`tree_active` with the stops and the active jobs of those trees, and nothing is written.
`reread` forecasts that refusal with the same function (`reload_plan.tree_active`) from
the same inputs. An admitted one records `restart_boxes: []` and applies in its admission
step. A job outside every box that is no BOX in either catalog is updated as any other.
Any admission with nothing to stop goes from IDLE to APPLIED in its own step (update.07).
It swaps the catalog, then commits its `config intent`, its configuration row and its
`config applied`, with the discharged records and the CONFIG mark, in one transaction,
with no yield, answer or snapshot between the swap and the commit. After a crash the
store holds the old revision and no trace of the request, or the whole application, so
no restart resumes such an update; a failure between the swap and the commit is a crash
(DL-560): the engine dies and replay installs what the store holds. The lock is proved
before the swap, and a COMMIT that fails is rolled back. The intent stays first, keeps
its shape and still answers a retry by its id.
An update that stops jobs keeps the separate intent, the stops in STOPPING, and the
application at the first look that finds none open (update.08, DL-562).
An intent's `restart_boxes` is `[]`, and an absent key reads the same. Before recovery
acts, a value that names box roots is refused by name as retired (DL-562), and any other
value as malformed (DL-489).
An unfinished stop keeps the update in STOPPING; this path has no cancel verb.
An update is atomic across the jobs it names: those it adds, changes or removes, as its
recorded stop list and dispatch filter name them. Their processes are stopped, none of them is launched while the
update waits, and the new definitions are published once, after every stopped process is
gone (DL-522).
A swap leaves a kept row untouched, so a member whose edit changed the condition it waited on
is owed one plain attempt (DL-564). The rule: the plan lists the job as changed, its lowered
`condition:` differs, and its new definition puts it in a box with no date conditions. The
application selects the names on update.07 and update.08 and records them in `config
applied` as `woken`, and the segment carries them. The oracle holds them with the owed scan.
The first input after the swap makes each attempt after the queue's scan, in catalog order,
if the member is INACTIVE, not in its box's ran set and not marked resolved; the chart's
gates decide the rest. The cause names the configuration rev. Replay takes the names from
the segment alone and a snapshot carries them, so live, replay and restart agree. After a
death between `config applied` and its time advance, the restart feeds no input, and the
attempt is made in the time half of the first input, ahead of that input's own verb: an
operator's ON_HOLD of the member sent as that input is overtaken, as the swap's queue scan
already is. Other changed jobs, and jobs whose condition names a changed job, wait for the
next event that concerns them.
A swap writes no global. An update seeds each global its estate declares and the live
estate did not, when no row holds it (SEM-08, DL-579). The application selects the names
on update.07 and update.08 and records them in `config applied` as `seeded`, only when
there are any, and the segment carries them. The oracle holds them with the owed scan.
The first input after the swap stores each declared value as written before the queue's
scan; a declared `DELETE` is the text. As at a `SET_GLOBAL`, the revision moves in that
input and its decision names it; a deleted global continues from its tombstone. After the
members' attempts, each job whose condition reads one or more seeded globals gets one plain
attempt, in catalog order, unless the members' pass made it one; the cause names the
configuration rev and the globals it reads. Replay takes the names from the segment and the values from that
rev's configuration, and a snapshot carries them, so live, replay and restart agree. A
global with a row, one both estates declare, and one whose declaration the update removes
are untouched. The update's answer, `reread` and the plan do not show the seeded names.

Without `engine.db`, genesis is allowed only without surviving runtime
evidence (DL-443, DL-445). Attempt entries under `runs/`, material under
`plans/`, any entry under `logs/` (including empty output files), any
`perimeter.jsonl`, legacy `journal.jsonl` or `wal/`, a nonempty `leader.lock`
(including malformed contents), SQLite sidecars or a control socket refuse
with exit 2 and a message naming the evidence.
An unreadable evidence location also refuses. Detection precedes file
creation, permission changes, lock-note writes, estate Python evaluation
and signals. Eligibility is rechecked under exclusive ownership.
Settings, config and inputs, empty `runs/`, `plans/` and `logs/`, and an empty
unlocked lock permit genesis. Lock contention refuses. There is no
force-fresh option; a new engine needs a distinct fresh root. Complete
omission of runtime evidence cannot be distinguished from provisioning.
Configured output paths and client archives are not searched. Moving output
does not permit genesis while another witness survives. Arbitrary files do
not become witnesses merely because a job might have written them.

**Resume.** `dsl41 run` resumes an existing store automatically;
`--resume` is accepted as a no-op (DL-428). Restart is the live engine
starting with non-empty state (DL-433):

1. Hold `leader.lock`. Refuse foreign schema/state versions, a missing
   `root_id`, a store with no journal record, a different clock domain, an
   invalid launch configuration, or a missing interrupted-update plan before
   writes or signals. A cleanly stopped state-29 root is converted on a copy,
   these checks run on the copy, and the conversion is the first write
   (DL-601; protocol-evolution §4).

   A store with no journal record (the store's sequence high-water mark is 0)
   is a first start that did not finish: genesis commits the schema, the
   configuration and the first records in separate transactions, and a death
   between them leaves such a store. The refusal names the store, tells the
   operator to remove it with its `-wal` and `-shm` files if the root has never
   run a job and to restore it otherwise, and exits 2. A store whose records
   were pruned still holds the mark and resumes (DL-504).
   A store with no tables at all, left by a death inside the store's creation, is refused
   as not a dsl41 store, and the remedy is the same: remove it if the root has never run a
   job (DL-504).

   The state the engine cannot run without is decoded and checked here, before the oracle is
   built, a record is written, a process is signalled or the socket is bound (DL-585): the
   latest snapshot; every record after it, read through the append's prepare (§7, DL-584); the
   store's first record and newest instant; the configuration rows of the opening revision, the
   active one and each revision the tail applies, each against the digest stored with it, with
   each `seeded` name one its revision declares; the update in STOPPING as its resume reads it
   (token, `live_rev`, stop entries, filter), from the tail or the snapshot, each stop entry's
   job one of the running configuration and an entry naming an open attempt naming that
   attempt's job and run, and its plan, decoded from the bytes whose sha256 `plan.json` names,
   read once; the held evidence; and, before the snapshot, only the `config applied` records a
   resumed file watch reads, streamed. A value that does not read or breaks an invariant
   refuses the start as an `EngineError`, exit 2, naming the store, the record (its seq,
   configuration rev or plan token) and the field, and telling the operator to keep the root as
   it is and escalate. The snapshot's allocators, run numbers, revisions, spent units and
   frontier indices are integers, not booleans and not negative, checked before a model reads
   them. A waiter rank is held exactly by a QUE_WAIT row of the snapshot's jobs table (a
   tombstone keeps a removed waiter's QUE_WAIT and no rank); ranks are positive, distinct and
   at most `enqueue_counter`. Timer tokens are positive, distinct and at most `timer_seq`,
   checked apart from the ranks. A plan, in the tail or the snapshot, has the one step its kind
   names: a dispatch step has the replacement's run id, an ordinal from 2, a timestamp in
   `DSL41_SCHEDULED_AT` and the cause it follows; a feed or hold step has a STATUS payload
   naming the plan's job and run, and nothing else; a hold is FAILURE. An outcome's stored end,
   when not null, is a timestamp convertible to UTC, whatever its type, and so is a dispatch's
   start time. A plan's saved end is a timestamp with no zone, as the engine's instants are; a
   pending start's instant and a record's times are timestamps. A fault of the machine (a
   locked database, a full disk, an unreadable mount, out of memory) is not the content's: it
   keeps its code. The engine reads a snapshot's bytes back as a restart reads them before it
   stores them: one that does not read, or that holds no `position.last_at`, is not written,
   and the engine fails as on a failed write, exit 1. The newest instant is read from the rows'
   stamps alone.

   `dsl41 journal` and `dsl41 runs` read a store the same way and start nothing. A record the
   replay does not need that does not read is left out and named in one warning line on
   standard error, and the rest is read, `dsl41 runs` taking nothing from it; a row that does
   not decode, or an input, a decision, a configuration's application, a seeded name or a
   configuration row that does not read, refuses the read by name, exit 2.

   For a legacy launch: on a root no update touched, a catalog-hash mismatch
   refuses, so semantics never drift silently; a changed estate needs a fresh
   run root. Socket reread/update refuse JIL-only launches (DL-463). A legacy
   root with an open version 1 update refuses as retired (DL-486). On a root
   an update touched, compare the launch's estate job by job with the applied
   configuration, or the open update's version 2 candidate, ignoring paths
   (DL-432). A runtime-profile mismatch refuses
   by name, except that the currently supplied `kill_signals` list is accepted
   for later kills (DL-462). A resume with different switches is refused, the same as a changed
   `--timezone` (§8a). A main-config restart skips the launch
   estate check and uses the stored revision (DL-437).
2. Restore snapshot plus tail. Instantiate every open command attempt
   before the first loop step.
3. Run the start-up function (DL-580). On Linux it scans `/proc` twice,
   50 ms apart, for the processes carrying this run root's marker, and takes
   the union. Nothing found, nothing waits. Else each gets TERM. The grace
   polls every 50 ms, no sleep asking for more than what is left of
   `grace_term_s`; it ends early when two polls in a row find nothing, and at
   its end KILL goes to the union of its last two polls. A failed scan never
   counts as finding nothing. One log line names the pids TERM and KILL were
   sent to; each failed signal is one more line, each distinct scan error
   one line, once. It asks nothing
   about attempts: no spawn record, group, start token, boot id or record is
   read for it. Off Linux it does nothing. Its grace is the one wait of a
   start; startup awaits no wrapper, spool or record.
4. Bind the control socket before catch-up. `status.engine` stays STARTING.
   In record order, observe each open attempt once and take up each FW log.
   Missing command records mean `unobservable{engine_death}`, or the first
   recorded stop's cause. A wrapper record written after this observation is
   not read.
5. Complete owed plans in sequence order, discharge pending starts, and
   take one look at a resumed update. Its application stays a loop step.
   Advance time last, lift the recovery barrier, release deferred
   dispatches, then record `engine started`. A committed RESUME carries downtime settlements (DL-591).
   Catch-up steps use the journal's last instant. A stop during catch-up
   records `shutdown_during_startup`; the next restart takes unfinished
   steps again.

After the RESUME decision commits, startup stderr reports missed starts as one total
and one line per affected job (§15 E9, DL-476, DL-483). Jobs on ice and jobs
already armed on hold at start are left out. Held jobs that are not armed and
noexec jobs count. This includes `dsl41 run --ui`, before
the terminal UI attaches. A first start or a restart with no remaining missed
starts prints no missed-start report.

A command attempt with a dispatch record and no directory follows the
interruption rule, including replacement for an idempotent run (DL-428).
An FW watch with a dispatch record and no directory is relaunched as an
idempotent read (DL-425), unless an update that is stopping holds its job
or has selected the watch for a stop: that update takes the watch up or
closes it after its application (DL-526). An application that finishes while the
engine drains launches no watch it takes up: the watch keeps its open attempt and its
log, and the next restart takes it up (DL-565). The restart treats it as a watch the
drain cancelled: a watch's recovery does not read the open attempt's `stop` cause. A
deadline that ends the run before the restart closes it there with no launch.
A watch is taken up in one place, `Engine.take_up_watch`, after an update's application and at
a restart (DL-566). An open attempt whose job a committed `config applied` after its `dispatch`
names in `changed` is replaced there, not resumed: it is closed once as `stopped` with cause
`update_stop` and the interruption rule's plan, and its log is not read for a completion. The
restart reads those records from the oldest open watch's dispatch on, before the snapshot too.
A restart alone replaces nothing.
A derived start with no dispatch is pending work;
reconciliation and overdue deadlines run before launch. A run with neither
a dispatch record nor a derived start is left as it stands, for the
operator (DL-425). A start superseded by the current oracle row is not
launched (DL-232). All reconciliation injections are recorded in the store
with source=reconcile.
A derived start stays pending work only while no later input ended its run
and no later update removed or retyped its job (DL-551).

A refused status, a refused `spawn.json` with no status
([wrapper protocol §3](wrapper-protocol.md#3-spool-format-frozen)), or a split
FW log, is quarantined with its reason, the command pid a readable
`spawn.json` names, and the pids step 3 found carrying its marker (DL-433,
DL-582). A readable status decides beside a refused `spawn.json`, whose start
time and pid are then unknown, one line in the log.
Quarantine forces a hold wherever the interruption rule would rerun or hold;
the oracle's own end still stands. Missing records and failed process scans
are not quarantine. A scan or a signal of step 3 that fails is one line in
the log; nothing is held, retried or quarantined for it, and what it missed
lives on (DL-580).
An FW restores scalar or per-path sampled progress from `watch.jsonl` without a
second `start`. A completing observation supplies its completion without re-polling
(DL-129, DL-461), even if the file has disappeared. Only attempt one's first poll can be
complete under `fw-existence=immediate` (DL-566).

**Process identity.** Every CMD dispatch carries the marker
`DSL41_COOKIE=<root_id>.<run_id>` (DL-431, DL-433).
The store creates `root_id` at genesis; the same prefix covers attempts
across restarts. The command gets the marker through the spec's `env` and
its children inherit it; the wrapper carries none, so no scan finds a
wrapper (DL-580). The engine reads the marker only at a start on a run root
with a store (step 3) and for a lost wrapper (DL-576), on Linux, from
`/proc/<pid>/environ` of the processes its uid may read, and signals what it
found with a plain `os.kill`. ENOENT/ESRCH means gone; EACCES/EPERM means
unreadable and skipped; other read failures cut the scan short, and it is
one line in the log. A process that drops the marker, changes uid or
becomes unreadable is outside this orchestrator's scope, and so is one
inside an `exec` at both scans of a look, which two scans 50 ms apart make
unlikely, not impossible (BUG-32). A scan can wait on a process stuck inside
an `exec` on a hung mount (BUG-123). Two engines started from copies of one
run root on one host share the marker and end each other's commands. A
helper a command left behind lives on until the next engine start ends it.
A restart inside a wrapper's grace finds no status yet and records the
attempt as ended with the engine, where the wrapper would have recorded the
stop a moment later; the follow-up is the same. The wrapper's late record
cannot revise the journal's outcome or the follow-up; offline history can
still read its end time (DL-580). [Wrapper protocol §3](wrapper-protocol.md#3-spool-format-frozen)
states the marker's limits.

**Permissions** (DL-66). Run roots are 0700; store, spool and command output
files are 0600 at creation. Resume tightens the root. An armed access map
with `socket_group` opens traversal to 0710 and the socket to 0660 after
tightening direct children ([access-model §8](access-model.md#8-filesystem-modes)).

## 8. Preflight — refuse loudly, run honestly

ERROR refuses the run. WARN prints, records in the store, and runs. Every rule ships the house
fixture pair.

ERROR:
- `runtime-variable`: a stream path references an unavailable variable,
  uses unsupported dollar syntax, resolves empty or contains NUL; or a
  `watch_file` contains dollar syntax (DL-447). Startup, reload candidates
  and replacement dispatches use the same pre-profile resolver.
  A variable set only by the profile is unavailable to a path.
  Profile-only command variables remain legal.
- `job_type` outside {CMD, BOX, FW}.
- `machine` set and not local. This rule and the `owner` rule below apply
  to `run` only: rehearse spawns no process, so preflight skips both there.
  Locality is decided against this runner's DECLARED IDENTITY
  (`--as-machine NAME`, repeatable, DL-52). The runner is
  TOLD what machine it is — no FQDN/reverse-DNS guessing. A job whose
  `machine:` IS an identity name runs here directly. Otherwise the name
  resolves through `insert_machine` (DL-49): an agent's `node_name`, a real
  machine's `node_name`/name, or a virtual pool's members (local if and
  only if ALL members resolve to the identity). A split pool is ERROR under
  `--machine-policy strict` and a WARN under `local-eligible`. Identity
  omitted => the forward hostname + localhost (zero configuration, no
  reverse-DNS). An undefined-and-not-ours name is foreign. A bad definition
  (missing `node_name`, empty pool, undefined/nested member, unknown/missing
  type) is ERROR — never guessed. Resolution is preflight-only and
  shell-side. The bisimulation gate is untouched. Remote dispatch (routing
  a foreign machine to another box) stays a §12 non-goal.
- `owner` set and not the invoking user.
- `envvars` set on a CMD job's `ExecSpec`: the adapter never applies it to
  the child environment (DL-240). `run` only; rehearse spawns no process.
- the execution-policy rules in the table below. `run` only; rehearse
  spawns no process.
- a non-BOX job whose `passthrough` carries `chk_files`: the pre-start
  disk-space gate is never evaluated (DL-240). `run` only; rehearse spawns
  no process.
- `run_calendar` / `exclude_calendar` that names a calendar absent from
  the loaded set (L018's lint WARN, fail-closed here — the same strictness
  split as L016-vs-DL-50 resources). Also a calendar reference that
  carries an unparseable date row, or that names an **extended** calendar
  that the interpreter refuses (DL-57/58/59: unknown or doc-defective
  tokens, missing holcal/cyccal dependencies).
  The ERROR carries the interpreter's reason. A valid extended calendar
  passes and is honored (§5). Open composition corners compile on pinned
  defaults and never refuse. The probe also surfaces generation-time
  refusals (for example, an exhausted replacement walk) as ERRORs.
- `timezone` not resolvable through the SEM-35 ladder (DL-62): not a
  `zoneinfo` name (case-insensitive), not in the supplied `--timezone-map`,
  not a POSIX fixed offset, and -- without a map -- not a unique zoneinfo
  city match (a unique match resolves with a WARN, not an ERROR). The
  message names the applicable remedy (`autotimezone -l` via
  `--timezone-map`; the full zone name for an ambiguous city).
  For a name missing from a supplied map, the message names the zone the city
  default would pick and the line to add; for an ambiguous city it lists the
  candidates instead.
- `resources:` that requires a resource with no `insert_resource` in the
  set, or with no parseable `amount` — an unsized semaphore cannot be
  honored (DL-50: fail-closed, stricter than L016's warn). A
  `--resource-capacity` override is not built.
  Unknown `res_type` (not R/D/T). FREE=Y or FREE=A on a `res_type: D`
  resource: release semantics undocumented (DL-287, Q12); FREE=N accepted.
  The same resource named twice in one `resources:` list — the demand is
  ambiguous. A `QUANTITY` above the
  resource's `amount`, at any priority — the job would wait in QUE_WAIT
  forever, and at a positive priority it would block every lower priority
  that names the resource (DL-255). A
  `job_load` above its machine's `max_load` on a job with a positive
  `priority` — it would wait forever and block every lower priority on
  that machine (DL-247); priority 0 or unset skips the load check and is
  exempt, and so is a pool machine. Malformed (non-integer) `job_load` / `priority` / machine `max_load`.
  Refused in BOTH run and rehearse
  (resource semantics gate the oracle in either clock domain).
- Oracle construction failure (surfaces IR-level refusals unchanged).

The execution-policy rules (`runner_preflight.execution_policy_preflight`, with
`runtime_policy.job_policy`) are one boundary for startup, restart, admission and
dispatch.
Each finding names the job, the attribute, the reason and the alternative. A job
gets at most one finding from `job_policy`, the first rule it fails.

| Code | Refuses |
| --- | --- |
| `owner` | The engine's effective account is missing from the passwd database (every job), or `owner` names another account or a malformed `user@host`. |
| `shell` | `engine.job_shell` that is not an executable `sh`, `dash`, `bash` or `ksh`, or a JIL `shell` attribute. |
| `job-class`, `permission`, `auto-delete` | The JIL attribute of that name. |
| `global-substitution` | `$$` in any execution field: AutoSys global substitution and the JIL PID shorthand are unsupported, so the shell would read `$$` as its own PID (DL-240). The alternative is a single-dollar shell variable in a command or `engine.job_env` in a path. |
| `external-instance` | A `condition`, `box_success` or `box_failure` atom that names another instance. |
| `n-retrys` | `n_retrys` that is not an integer from 0 through 20. |
| `fw-execution` | `profile`, `std_in_file`, `std_out_file` or `std_err_file` on an FW job. |
| `watch-pattern` | An FW `watch_file` pattern other than `*` or `?` in the final component (brackets, braces, backslash, `**`, NUL or empty). |
| `notification-unsupported` | A nonempty `notification_template` or `notification_alarm_types`. |
| `heartbeat-unsupported` | A nonzero `heartbeat_interval`. |
| `notification-hook` | `send_notification` enabled with no `engine.status_hook` (§4). |
| `runtime-attribute` | A malformed integer or y/n value in a runtime attribute (`heartbeat_interval`, `send_notification`, `min_run_alarm`, `max_run_alarm`, `alarm_if_fail`, `alarm_if_terminated`). |
| `profile` | On a CMD job, a site or job profile that is not a literal nonempty path to a readable regular file. |
| `std-file` | An output prefix on `std_in_file`, a target that is empty, starts with whitespace after the prefix, or holds NUL (§6). |
| `ulimit` | A malformed pair list, an unsupported or repeated resource, a soft limit above the hard limit, a value the host cannot represent, a hard limit the account cannot reach, or `ulimit` on a job that is not CMD. |

WARN:
- `run_calendar` whose eligible day set (run minus exclude) is empty, or
  lies entirely before the run/rehearse `start` anchor (run: wall-now,
  rehearse: virtual `--start`). Then the job never fires (DL-56 dormant
  semantics — silent-never-fires is preflight's business). Extended
  sources probe their generator from the anchor instead (DL-57). An
  omitted anchor means now, so the probes run on every call (DL-213).
  The anchor is read as the job's local day, else the run's base zone,
  else UTC — the scheduler's own ladder, so the WARN names the day the
  engine names (DL-212).
- an **extended** `exclude_calendar` that covers every eligible day within
  two years of the anchor, on a job whose source is `days_of_week` — a
  standard exclusion can never cover a weekly source, an extended one can
  (DL-57). Two years is the probe bound, so the WARN says the job never
  fires within it.
- `timezone` read as a POSIX fixed offset with a NON-ZERO offset — the sign
  is west-positive, so `GMT+5` means five hours WEST of GMT. The WARN
  prints the offset it resolved to. A zero offset has no sign to misread,
  so it passes silently. A unique zoneinfo city match WARNs on a different
  principle: the name was guessed, and the remedy is `--timezone-map`.
- `known-unsupported`: an attribute requests behavior this release does not apply
  (DL-466; [lint codes](ir-design.md#9-linter-architecture-findings-not-treatments)).
  This includes positive BOX and FW retries (DL-469, DL-485) and pool `job_load`/`max_load`
  (DL-50, PENDING Qr3). Pool resource semaphores still apply.
  The check also runs during rehearse. Restart reports active captured warnings
  without lint refusal. Existing preflight errors remain hard.
- Cycle in the AND-success skeleton (graphlib `CycleError`): cycles are
  *legal* AutoSys (edge-triggered re-runs, DL-13, L010's territory). Thus
  this rule warns and disables `plan`, and it does not refuse.

graphlib's role is deliberately bounded to that skeleton check plus `plan`
(wave-by-wave `get_ready()` batches for acyclic estates). General
eligibility is predicate evaluation over the status store. That is the
oracle's edge-triggered referencer machinery, not a topological order.

**Load and resource rules the oracle applies.** These are not preflight
items. Plain `job_load`, `priority` and `resources:` are honored (DL-50)
and draw no WARN. An unsized, unknown-res_type or malformed resource is an
ERROR (above).

The oracle applies the vendor's load rules (DL-247). Only a job with a
positive `priority` checks its `job_load`: "The scheduler ignores any load
unit values defined for the job or machine when the job has a priority
value of zero", and 0 is the default. That job's load still counts against
the machine: "even when jobs have a priority of 0, AutoSys Workload
Automation tracks job loads on each machine". A FORCE_STARTJOB "runs even
if its load exceeds the machine's max_load value"; its units are held the
same way. A job waiting for load "automatically blocks all the lower
priority jobs that specify the same machine attribute value", on a fresh
start and on readmission; a positive priority is blocked even without a
`job_load`. Named resources gate every start, forced or not, with one
vendor exception: a FORCE_STARTJOB of a FAILURE or TERMINATED job that
still holds resource units starts on them and does not re-evaluate its
other resources (DL-256).

The oracle applies the vendor's named-resource rule too (DL-255): "A job
in the RESWAIT state for one resource name automatically blocks all the
lower priority jobs that specify the same resource name. It does not
automatically block higher or equal priority jobs that specify the same
resource name or a job that specifies a different resource name." The
blocked job has a positive priority and may be forced; a forced start on
held units is not checked at all (DL-256). The blocker has a positive
priority, names a resource the blocked job names, is short on any resource
it names (Broadcom KB 240816, AutoSys 12.0: a job waiting for its second
resource blocks jobs that need only its first), and has passed its load
check. That is, its load fits and no higher-priority load waiter blocks
it, since jobs still in QUE_WAIT for load "do not automatically block
lower priority jobs that specify the same resource attribute". A blocker
that holds units from an earlier run counts them as its own, as its
admission does (DL-256). A queued job holds no load: jobs "that enter the
RESWAIT state after the load balancing attributes are successfully
evaluated do not consume any load units". A start or enqueue that takes
machine load can send a resource waiter back to its load check, so it
owes an admit-only queue scan. The input pays that scan after every
referencer it woke.

Held resource units (DL-256). A renewable resource's units that a run's
FREE policy does not release stay held by the job after the run: FREE=N
always, and FREE=Y, or an omitted FREE under `renewable-free=Y`, after
FAILURE or TERMINATED. They count against the resource until the operator
sends `RELEASE_RESOURCE` for the job, or the job's next run takes them
over. That run re-uses them for the same resources and is never charged
twice. A depletable resource's units are spent.

## 8a. Semantic switches

A semantic switch names one place where dsl41 can read an estate two
ways. The rule for defaults (DL-252): where AutoSys behavior is
documented, dsl41 follows it. Where dsl41's own choice is safer or more
useful, dsl41 keeps it. Either way, the other reading can be selected
without a code change, so an incompatibility found after rollout can be
flipped by the operator.

The switches form a closed registry in `src/dsl41/semantics.py`. Each
entry has a name, its allowed values, its default, the value that matches
documented AutoSys behavior, and a one-line description. An unknown name
or value is refused with the allowed names or values. Nothing is dropped.

Set a switch with repeatable `--semantics NAME=VALUE` on legacy
`dsl41 run` and `dsl41 rehearse`, or in the main config's estate settings
(DL-437). The run help lists every switch and value.

Overrides live in the stored configuration's runtime profile and contribute
to `runtime_hash` (DL-252, DL-428). An explicit default is the same as no
override; no overrides writes `"semantics": {}`. Replay and offline readers
use that stored interpretation. Adopt changed interpretation through
`reread` and `update` (§7, DL-432), not a restart. Main-config restart
uses the applied revision; legacy launch drift checks still apply (DL-437).
A switch can affect a job's definition, its calendars or estate-wide
settings; the reload plan identifies the changed jobs and box refusals.

Defaults live in code. Changing a default changes how existing estates are
read, so it is a state-machine change and bumps `STATE_MACHINE_VERSION`.

Static tools that have no runtime profile use the defaults: `equiv`,
`lint`, `derive`, and the genesis credit of `rehearse --check-cadence`.
Preflight's oracle and calendar checks use the run's switches: `run` and
`rehearse` pass their `--semantics`, and reread uses the candidate's profile (DL-432). The cadence sweeps and the expected
tick counts use the rehearsal's own switches. The scheduler compiles
extended calendars under the calendar switches and places start instants
under `dst-start-times` (DL-260). Those switches are read back from the
scheduler into the runtime profile, like its timezone, so a profile that
disagrees with them is refused as drift before anything durable is
written. An engine also refuses a scheduler built under other values of
them, as a backstop. The switch a wired adapter reads (`fw-existence`) is
read back from the adapter the same way, and an engine given a pin or
`semantics` refuses an adapter built under another value (DL-280). A test
scans src for calls that leave `semantics` to
its default; only a short allow-list of static callers may.

| Switch | Values | Default | Documented AutoSys | Why this default |
| --- | --- | --- | --- | --- |
| `ice-lookback` | `true`, `ordinary` | `true` | `true` | A condition atom with a lookback qualifier whose predecessor is on ice. `true`: the atom is true, lookback ignored. `ordinary`: the qualifier is dropped and the ordinary on-ice table applies (s, d, n true; f, t, exitcode false). The "condition Attribute" page (AutoSys 24.2) says "If the predecessor job being evaluated for the look-back condition is currently in an ON_ICE status, it always evaluates to true. That is, any look-back evaluation is ignored." `ordinary` extends the Start Conditions on-ice table (SEM-20), which does not separate lookback atoms, to the lookback atom. Q10 is open. |
| `renewable-free` | `Y`, `A` | `Y` | `Y` | A renewable resource request (`res_type: R` or none) that states no FREE. `Y`: the units are freed only when the run ends SUCCESS; after FAILURE or TERMINATED the job holds them until `RELEASE_RESOURCE` or its next run. `A`: the units are freed on every completion. The "resources Attribute" page (AutoSys 24.2) gives FREE's default: "Default: Y", where "Y -- Frees the units only if the job completes successfully". An explicit FREE is not affected. This row settles Qr1. |
| `queued-recheck` | `0`, `1`, `2` | `0` | `1` | A job that can queue (it names a resource, or a positive priority makes it check machine load) and leaves QUE_WAIT. The values are the vendor's EvaluateQueuedJobStarts (Administrating > Configure a Scheduler, AutoSys 24.2). `0`: it starts without a recheck. `1`: its `condition`, `run_window` and `exclude_calendar` are checked again, but not `run_calendar`, `days_of_week`, `start_times` or `start_mins`. `2`: `run_calendar` or `days_of_week` is checked for the day too. A job that fails goes INACTIVE without starting, its arm is cleared, and its next start time starts it; a member of a running box that fails its condition waits and keeps the box running, the vendor's ACTIVATED. A `run_window` failure takes DL-246's disposition at that instant (the skip, or one deferral to the opening), and a day failure of a job with no start times of its own is deferred to its next eligible window opening, so no job waits for a tick that never comes. The vendor's default is `1`. dsl41 keeps `0`: a queued job met its conditions when it started. This row settles Qr6 (DL-50, DL-257). The day and window checks use the oracle's zone, which DL-253 aligns with the scheduler's base zone. |
| `fw-existence` | `stable`, `immediate` | `stable` | `immediate` | What an FW job with no `watch_file_min_size` does once the watched file exists. `stable`: wait for two stable qualifying polls under §6: size for exact paths, five metadata fields per pathname for wildcards and previously sampled attempts (DL-467), like a job with a positive minimum size — dsl41's own choice, because a file still being written is not complete. `immediate`: complete only if the original first poll qualifies, attempt one's (DL-566), `watch_interval` ignored for that poll — the vendor reading. The "watch_interval Attribute" page (AutoSys 24.2) says "If you are monitoring for the existence of a file (not the size) and the file already exists when the job runs, the job completes immediately. The watch_interval attribute is ignored." The "watch_file_min_size Attribute" page says "If you do not specify the watch_file_min_size attribute in your job definition, the job completes if the file exists (the default)." A job with a minimum size is unaffected by this switch either way (§6, E6). |
| `wekr-first-week` | `first-full`, `partial` | `first-full` | unknown | Where week 1 of a WEKR token's year starts (SEM-37). A WEKR token selects a week of the year whose weeks start on the anchor day. `first-full`: week 1 starts on the first anchor day on or after January 1, and the days before it are in no week, as in the C library's `%U`/`%W` numbering. `partial`: week 1 runs from January 1 to the day before that anchor day. The vendor text does not say; its example, "consider full weeks as those that start on a Monday", supports `first-full`. Both readings agree when January 1 falls on the anchor day, and both count `Mnn` back from the week that holds December 31. The switch reaches every job whose `run_calendar` or `exclude_calendar` has a WEKR token. This row settles Q11 (DL-259). |
| `dst-start-times` | `vendor`, `fold0` | `vendor` | `vendor` | `start_times` and `start_mins` on a one-hour DST change at 02:00 local, the shape DL-249 detects. `vendor`: a start time in the repeated 01:00-01:59 runs once, in the second (standard time) pass. `start_mins` run in both passes. A start time in the missing 02:00-02:59 runs in the first minute of 03:00, its minute read as seconds (2:05 at 3:00:05), and only the first such start time runs. `start_mins` ticks in the missing hour do not exist. `fold0`: the PEP 495 fold=0 reading. A repeated time runs once, in the first pass, and each missing time runs past the gap (2:05 at 3:05). "Standard Time Changes" and "Daylight Time Changes" (AutoSys 12.1 and 24.2) document the vendor rules. Other change shapes use fold=0 under both values; that is unverified. The scheduler and the oracle read the same value: the runtime profile reads it back from the scheduler, so a disagreeing scheduler is refused before anything durable is written, and the engine refuses one as a backstop. |
| `off-ice-in-running-box` | `next-run`, `same-run` | `next-run` | `next-run` | A job inside a box, taken off ice while its box runs and before it ran in that run. `next-run`: it sits the run out. A plain start of it is refused, the box completes without it while it reads INACTIVE (a terminal status given to it votes, DL-360), FORCE_STARTJOB still starts it, and the box waits while that forced start is queued; the box's next run clears the mark. "Start Conditions" (AutoSys 24.2 and 12.0) says "If a job is contained in a running box when it is taken off ice, the scheduler does not restart the job until the following run of the box, even if its starting conditions recur during the existing run of the box." `same-run`: it re-enters the run and may start on its condition's next edge, and the box waits for it; the reading of the AutoSys 24.0 Web UI help. SEM-20. |
| `box-terminator-on-terminated` | `true`, `false` | `true` | `true` | A box member with `box_terminator`, a subbox included, that ends TERMINATED: killed, given the status, killed while queued, or ended by `term_run_time`. `true`: it terminates its running box, as a FAILURE does. "Force the Job or the Box to Stop Running" (AutoSys 12.1 and 24.2) says "if the job completes with a FAILURE or TERMINATED status, the box terminates." `false`: only a FAILURE does, the reading of the value line of the 24.2 `box_terminator` reference page. SEM-14. |
| `box-start-all-members-out` | `complete`, `wait` | `complete` | unknown | A box whose start leaves no member in the run: every direct member on ice, or no members. `complete`: the start is a completion moment, so the box completes at once through the completion door, overrides first, then the default fold, which is SUCCESS over no member that ran. `wait`: the box stays RUNNING until an operator acts; the rest of DL-304 (an iced member that is live, or holds a live or queued job, is not out of the run) applies under both values. No vendor sentence names the case. "Basic Box Job Concepts" (AutoSys 12.0 and 24.2) keeps a box RUNNING "as long as there are jobs in it with ACTIVATED or RUNNING status", and "Events" (12.0 and 24.2) says of JOB_ON_ICE: "If the job is in a box, the scheduler does not execute the job for the entire run of the box." The runbook's Q15 protocol settles which value AutoSys follows. SEM-11, DL-304. |
| `idle-box-iced-member` | `ignore`, `vote` | `ignore` | unknown | A box that is not running and re-derives its status when a member changes (SEM-15). `ignore`: an iced member that is out of the run, on ice with nothing inside it live or queued, is dropped from the re-derivation, as an INACTIVE member is, so a completed box does not flip when a job inside an iced subbox, or an iced member given a status, ends later. Nor is such a member's own change a verdict: if no other member votes, the box keeps its status, so a box that never ran stays INACTIVE; when the member that changed is in the run, DL-242's vacuous SUCCESS stands. An iced member that is live, or holds a live or queued job, is not dropped: its own status votes, and a live one blocks the re-derivation. `vote`: the iced member's status counts. A member that is not iced votes under both values. "Basic Box Job Concepts" (AutoSys 12.0 and 24.2) ignores only INACTIVE members and does not name ON_ICE; "Job States" (12.0 and 24.2) says an ON_ICE job "is removed from the job stream but is still defined", and SEM-11's fold already skips such a member (DL-304). The runbook's Q16 protocol settles which value AutoSys follows. SEM-15, SEM-20. |

## 9. Time domains (E2)

`Clock` protocol: `virtual`, `now()`, `wait_until(t, interrupt)`,
`sleep_until(t)`, `next_sleeper_due()`, `pending_sleepers()`. The first
three are the engine's; `sleep_until` is the adapter's only legal block; the
last two are the virtual domain's bookkeeping, and the real clock answers
None and 0 to them. **RealClock** sleeps
(interruptible by queue activity). **VirtualClock** jumps to the next wake
instantly. The oracle takes explicit timestamps everywhere, which makes
this jump possible.

In the real domain, a backward wall-clock step does not refuse an input
(§4, DL-493). A warning on stderr has the prefix `dsl41: WARNING:`, the wall,
the instant engine time resumes at and the gap in seconds. It appears at the
first reading below engine time and each further backward step there.
Inputs while the wall catches up do not repeat it. A broken stderr does not
stop the engine. The observation state is local to the engine process and
adds no store record. `status.clock_hold` shows the wall and the held instant
([control protocol §4](control-protocol.md#4-query-verbs-frozen-response-shapes));
`query status` prints a notice. The terminal UI does not show the hold.
A real-domain restart seeds engine time from the latest retained record
stamp, including records covered by the latest snapshot, whatever the kind.
It raises the admission frontier to `last_at`: the latest opening, input,
dispatch or drop stamp.
It starts without waiting for the wall. Store identity, configuration,
version and clock-domain checks still apply. Snapshot intervals and their
last-taken time, adapter timers, file-watch polling and the wrapper use the
raw clock. The virtual domain keeps its stamp and jump rules and remembers
no engine-time floor.

- `dsl41 run` — RealClock + real adapters + control socket.
- `dsl41 rehearse` — VirtualClock + FakeAdapter + optional scenario, in
  batch mode. It exits when quiescent (no queued events, no due timers,
  no occurrence within the horizon). Same engine loop, byte-identical
  trace format. `--check-cadence` (DL-182/DL-184) compares each job's
  observed run count — a run_number delta — against a typed cadence
  bound and exits 3 on deviations; `--cadence-policy` declares intended
  exceptions; `--sweep fail` replays the estate once per start-gate
  producer with that producer's first run scripted to a SEM-09 FAILURE
  and reports the suppressed-run inventory (the dynamic L022);
  `--sweep flags` replays once per (global, region value, reset
  variant) on the equivalence literal regions, checking global-gated
  consumers under the pinned flag (the L021 globals exclusion,
  recovered dynamically). The expectation side lives in
  `rehearse_check.py`.

Rehearsal reports closed schedule intervals from decisions and applied swaps.
Each interval names its job, reason, count and first and last slot. The JSON keys
are `schedule_settlements` and `schedule_open_busy`. The latter counts slots
through the rehearsal horizon while a job is still busy. Text output shows
schedule accounting after the trace or cadence report. Idle refused attempts
stay in the trace. Cadence verdicts compare run-number changes (DL-591).

## 10. Control plane

The control plane is a Unix domain socket in the run directory, mode 0600
(0660 to a named `socket_group` when the DL-146 access perimeter is armed —
`docs/access-model.md` §8), with a JSON-lines protocol. Every request names v5.
Retired control dialects refuse by name (DL-498).
The engine's own account may wrap one request in `as` to state the person who
acts; §11 names the client and access-model §9 owns the rule (DL-499).

Every CLI command taking `--socket` uses `DSL41_SOCKET` when the option
is omitted (DL-459). An explicit option wins; missing both is an argument
error. The absolute socket path must fit the operating system's Unix-socket
path limit. A relative bind beneath a deep cwd can succeed while the
exported absolute path is too long for a client to connect.

Mutations are `sendevent`, `engine_stop` and `update` (DL-429, DL-432).
`reread` prepares and reports a candidate, stages its read in memory and changes no
revision or record (DL-463, DL-569). The socket also serves queries and streaming `subscribe`. `docs/control-protocol.md` is the
frozen inventory; what follows is what each is for.

- **sendevent parity** (maps 1:1 onto oracle EventKind): STARTJOB,
  FORCE_STARTJOB, KILLJOB, SEND_SIGNAL (DL-586), ON_ICE/OFF_ICE, ON_HOLD/OFF_HOLD,
  ON_NOEXEC/OFF_NOEXEC, DISARM (DL-158), RELEASE_RESOURCE (DL-256),
  SET_GLOBAL, CHANGE_STATUS (inject STATUS). KILLJOB accepts `-k LIST` through
  control v5; an older server refuses it without a downgrade (DL-462, DL-498).
  SEND_SIGNAL requires `-J` and `-k LIST`, as the vendor's does; it sends the
  list to the running command's process and moves no state
  ([control-protocol §3](control-protocol.md#3-mutating-verb-sendevent)).
  The `sendevent` command takes the event positionally or as `-E EVENT`, and it
  also takes the vendor's names JOB_ON_ICE, JOB_OFF_ICE, JOB_ON_HOLD, JOB_OFF_HOLD,
  JOB_ON_NOEXEC and JOB_OFF_NOEXEC. It sends the name without `JOB_`, so the
  engine, the store and every reply carry dsl41's name. It drops the spaces around
  the name and the value of `-G`. SET_GLOBAL with the value `DELETE` deletes the
  global (SEM-08).
- **Queries**: `status [job]`, `trace [--since seq]`, `explain <job>` — the
  job's condition shown with per-atom truth over the current store (the
  Cond IR makes this nearly free), `spec <job>` — the preserve-rendered
  post-placeholder JIL block the engine loaded (DL-64; served from an
  optional spec_texts map, jil:null when the embedder has no source),
  `deps <job>` — upstream entities the condition references plus the
  downstream jobs whose conditions reference this one, straight from the
  oracle's edge-trigger index (DL-65: the blast-radius view), `timers` —
  every pending oracle timer plus each scheduled job's next calendar
  tick, due-ordered (DL-65); `due` is nullable (DL-68): live
  filewatches join as trailing rows with `due: null` (they fire on a
  file, not a clock), `global <name>` / `globals <names>` — a named
  global's value and its revision, inserting nothing (DL-87), `catalog` —
  the running catalog, its hash, settings, revision, each row's status and
  run number, and the tombstones' flags, with environment values removed below
  the OPS tier (DL-432, DL-447), and `plan`
  (acyclic estates only). The
  status response also carries per-job `job_type`/`box_name` (the §11
  tree), `started_by` — the trace cause of the most recent actual start
  — `state_rev` (the revision an `expect` may name, DL-87), `held` (always
  false; it only keeps its place in the row, DL-94 and DL-528), plus,
  for a live FW run, a `watching {file, interval, min_size}`
  object (DL-68), and a `spec_drift` flag — a lazy re-check of the
  input files and globs against the loaded ones; the flag tells the operator the running catalog
  differs from disk. `reread` reads and stages disk changes; `update NAME` adopts the staged
  read (DL-463, DL-569). The optional per-job reread annotation and the `staged_read` block
  are the staged read's: a reread of the disk replaces it, and an applied update and a
  restart drop it (DL-569). Drift still compares against the applied capture. The CLI adds
  scriptable predicates `is-success`/`is-failed` (print status, exit
  0/1) over the status verb.
- **subscribe** — stream the store's wire records from a seq (the UI feed;
  control-protocol §5, DL-428).

Every control input is recorded in the store like any other injected event
(source=control). The store is the audit trail of engine decisions — no
second log carries them. Access decisions at the DL-146 perimeter go to
the perimeter journal (`docs/access-model.md` §6) and never enter the store
(DL-148).

## 11. UI — one Textual app, terminal and web (E3)

`runner_tui.py`, an optional extra `dsl41[ui]` (textual, plus
textual-serve for web). The core package keeps its three runtime
dependencies.

The app is a **client of the control socket only** — never in-process with
the engine. This split is forced, not stylistic. textual-serve spawns one
app instance per browser session, so an in-process engine hands every
viewer a private universe. Views: a pending banner under the header (an update that stops its
jobs, the staged read, or files on disk no read took — DL-570), an update pane on `u`
(one `reread` answer: the read, the stops applying it would make now, the changes and the
findings; `a` and `y` send `update` with the read it shows — DL-571), jobs table
(status, the staged read's row mark beside the job (DL-463, DL-570), run_number, pending
timers/alarms), explain pane (why the selected job has not started, from
`explain`: the instant, the deciding gate, the condition's atoms, capacity, the
dispatch wait and the wakes, each line naming a job a link that `e`, up, down
and Enter follow and Backspace retraces — DL-535),
log tail (the §6 std files), event console (sendevent verbs), job-details
popup (the `spec` block + `deps` needs/blocks lines + a short log tail),
and the read-only triggers view on `t` (the `timers` verb live with
countdowns, plus one row per armed job — DL-68).
The header clock and every owned timestamp in the TUI use the host's local
time as `YYYY-MM-DDTHH:MM:SS`, without an offset (DL-473). The repeated
autumn hour is ambiguous on screen. Job logs and source JIL remain verbatim.
`query status` defaults to focused text (DL-482). `--style neutral` gives the
complete jobs table; `--brief` selects that same table, including `REV`.
With a job filter, `--brief` prints only that job's row. Explicit
`--brief --style focused` refuses.
`query status JOB` or `--job JOB` retains every response field as labelled
text. A different positional JOB and `--job` refuses; equal names are accepted.
LIVE statuses count as running, FAILED as failed, QUE_WAIT as queued;
SUCCESS and INACTIVE have their own counts. Other statuses count as other.
These counts partition all returned jobs. On-hold, on-ice, noexec and armed
are counted separately as flags. STOPPING keeps its committed status count
and appears once under stopping or interrupted work in focused output.
Focused reread forecasts group names by change and action, with a count and
three names followed by the remaining count. Status labels, reread annotations
and the flag join use the shared control helpers.
All text values escape line breaks. `status_at`, timer dues and interrupted
start/end times use the same local format. An `ok:false` answer prints its
error text and exits 2. `query status --json` keeps the complete UTC JSON and
exit codes; it refuses `--brief` and explicit `--style`. Status has no reload
capability field, so its source-drift sentence gives no reload advice.
Engine, storage and socket timestamps stay UTC. `query trace`, `query timers`,
`runs` and `journal` keep UTC output. No timezone switch or setting is provided.
The screen has three splits (DL-520): the table column against the side column,
the explain pane against the log pane, and the console against the area above it.
The first two are ratios and the console is a number of rows.
The handle of a split is the two border lines that meet there.
A first-button press on a handle and a move set the split so the border follows the pointer.
The release ends the drag, also outside the handle, and a move with no button held ends it too.
A press and release without a move changes nothing.
A drag that starts on a handle selects no row, folds nothing, opens nothing and starts no text
selection; a press anywhere else does what it did.
The press owns its release and the click made of it: when the drag ends early, by a change of
size, a lost focus or a dialog, they still reach nothing under the pointer.
The handle is only the lines that meet: with the pager's prompt open its bottom line is the log
pane's, and the filter line's border is no handle.
The two lines take the accent colour while the pointer is over the handle and during its drag.
Their titles and subtitles keep their colour.
`+` (or `=`) grows and `-` shrinks the focused pane by 5 points of the ratio or 2 rows:
the table column, the explain or the log pane against the other, or the console.
In a text line these keys are text. The triggers view and the verbs screen ring the bell for
them, and other dialogs ignore them.
`]` and `[` move the log against the explain pane, `}` and `{` the table column against the
side column, by a fifth from where the split is.
Every way of resizing keeps the limits: no pane narrower than 20 columns, the explain pane
at least 3 rows, the log pane 5, the console box 6, so one line of events shows above the
command line, and the area above it 8.
A screen too small for a split's limits keeps that split as it is.
A change of the terminal's size keeps the ratios and the console's rows, within the limits.
`m` maximizes the log pane, which fills the screen as it did before any resize, and nothing
resizes while it is maximized.
The sizes last for the UI process; nothing is saved. `pane_layout.py` holds the arithmetic.
Navigation at estate
scale (DL-65): the table renders the box tree from the status response's
box_name (fold a box with space, all with z; a folded box shows its
hidden count and a red problem tally), `/` opens the filter line, `v` cycles
all → problems → active — filtered and non-all views flatten so a match
never hides inside a fold. The console focuses with `:`.
In the tree, a first-button click on a box's indent or marker selects the box
and folds or unfolds it; it opens no details (DL-512). The table's lower border
names the fold keys: `space fold · z fold all` on a box with members, `z fold all`
on another row of a tree that has one, and nothing in a flat view.
The filter line holds words separated by spaces (DL-511). A job is shown
when every word matches it. Letter case is ignored, and a word is read by
its first character:

| Word | Matches a job when |
| --- | --- |
| `\text` | the name contains the text as written |
| `!word` | the word that follows does not match; a word takes one negation |
| `=glob` | the whole name matches the pattern; `*`, `?` and `[...]` are wildcards |
| `@glob,glob` | the whole name matches one pattern of the list |
| `~regex` | the regular expression is found in the name; a space in it is written `\s` |
| `status=value`, `status@value,value` | the status is that one, or one of the list; a value is a status name or a start that fits exactly one status |
| `box=glob`, `box@glob,glob` | the name of the job's own box matches; a job in no box matches no pattern |
| `field!=value`, `field!@list` | read as `!field=value` and `!field@list` |
| any other word | the name contains it, with the same wildcards |

The line is read at each keystroke; a refused word shows one message under
the line and leaves the filter in force, which goes on applying to each
status answer. Enter keeps a good line and stays on a refused one, Escape
clears the line and the filter, and the table's title shows the filter in
force. `job_filter.py` reads the line; DL-511 lists the refused words.

A person's pattern is matched under a limit of the process's processor
time (DL-514): 0.25 s for a pass of the jobs filter, 5 s for a pass of the
log pager. One bounded pass covers a table render, a pager rebuild or a
batch of new log lines, and it changes nothing until it ends. A new search
matches only the lines the pager's filter shows, so it never runs that
filter again; clearing a search runs no pattern.
A stopped draft in the filter line is refused with its message, and the
filter in force stays. A filter in force stopped later, by a status answer
or a change of view, is cleared once, with a console line, and the table
shows the whole view. In the pager, a filter or search stopped at the
prompt is refused there, and the view stays. New lines enter the buffer
first; if they stop the filter or search in force, both are cleared, the
title says so until the next pattern or another log, and the view is
rebuilt without them, keeping its place when it was paused.
Verb keys act only while the jobs table has focus; KILLJOB and
FORCE_STARTJOB from a key confirm first, showing the target, its box
members, and the revision the request will name, frozen when the modal
opens (DL-187). Keys can arrive in a burst, and the keys behind one that opens something are
handled before it is open (DL-518). A key that opens a text line (`:`, `/`, and the pager's `/`,
`?`, `&`) moves focus before its action returns, so no key queued behind it reaches a verb key of
the table; a key behind `m` is a pager key, since focus goes to the log on purpose. From the
moment `k`, `f`, `d`, Enter or a quit that asks is handled until its dialog or popup is open or
refused, the table's verb keys ring the bell and send nothing. Quit is never held back: a viewer
can always be left, also while the engine does not answer. Tab in the filter line
stays in the line, as in the console line. A letter queued behind an opening key is dropped, not
typed into what opens. Escape cancels a console line. F1 toggles the help panel.
F1 on the console line opens a screen of its own, at full width, in place of the help panel
(DL-516). It shows every verb with its key and meaning, every status `CHANGE_STATUS` takes, and
three examples, and it scrolls from the keyboard. Escape, `q` or F1 closes it and returns to the
line as it was. Tests hold its two tables in `console_words.py` to the verbs and statuses the
engine accepts and to the table's keys. While a person types, the line suggests in grey a verb,
after `CHANGE_STATUS` a status, then a job name from the present status answer. It never suggests
`KILLJOB` or `FORCE_STARTJOB`, whose keys ask first: a typed verb is sent without a question
because typing it in full is the intent (DL-187). Right at the end of the line takes the grey
suggestion. Tab, with the cursor at the end, takes the grey suggestion when one shows, so the
line becomes what the person sees. When none shows, as after a focus event or before the
suggestion is filled, it sets the line to what the completion rule gives for its text and the
present job names, computed at that moment (DL-519). Tab never leaves the line; with no
completion, or the cursor inside the line, it rings the bell, and Escape leaves.
A refused query is reported in the console and the subtitle, never shown
as an empty estate. A detached `dsl41 ui` exits 2 on a status answer with
`ok: false` and `access_denied`, before asking for its history (DL-499).
It prints the engine's text on stderr. `run --ui` keeps the query-fault display.
The console prints the first scheduler-origin `START_REFUSED` for each job and cause.
It counts identical repeats silently.
Before that job's next different entry, it prints one dim summary.
Operator refusals and unrecognised origins print every time.
Origin comes from the trace entry's `start_source`, never from its cause text.
An input's start that a run window postponed and that is refused at the opening
has no origin. It prints every time and is not counted in details or rehearsal.
The L010 bounded-loop refusal is an internal wake, not an input's start.
It carries none of the three refusal facts, prints every time, and is not counted.
Console repeat counts belong to each UI session. They flush before an engine
restart's line and when the viewer joins the history again (DL-480). Without a
later entry, the console shows no repeat summary. Quitting loses pending counts.
The console reads the stored entries of `transitions`, never `trace` (DL-541).
The viewer checks each answer against the schema of the fields it reads (present
where the contract says they always are, and of their types) and trusts the engine
for the rest; relations between fields are the engine's to keep, and the engine's
tests hold it to them. One decoder turns an answer into a typed page or refuses it
whole, with a diagnostic naming the verb, the field's path, what was expected and
what came; every reader uses the typed page, and a refusal whose `code` or `error`
is not a string is refused the same way. A line that is no JSON object is the
transport's failure (`ControlClient`: "response is not a JSON object"): the viewer
reads it as a lost connection, and a later alarm rescan it broke ends incomplete. A
malformed answer means, for the join with its alarm scan, a refused query (one line
with the diagnostic, nothing held, the next pass joins again); for the follow, one
such line, and the cursor stays; for a later alarm rescan, incomplete alarms; for
the pager, one line, and it keeps its place; for the details popup, an unknown
total.
Each pass draws the jobs table from `status` before it reads the history.
The first read is 500 entries backward, shown oldest first; its
`[watermark, 2^63 - 1]` is the join point. A join is whole or not at all: a
disconnect or a refusal in its page or its alarm scans leaves the viewer not
joined, and nothing is shown or held until all of it is read. Each wake and poll
reads forward pages from the cursor with the history token, at most 4 in a pass
and the rest in a trailing pass, and checks the read header and continuity before
a page's rows are used. A new history token that continues the held history is an
engine restart: its console line waits until the first row above the old token's
`continuous_through` is written, across pages and passes, or until the follow
reaches the watermark; the console and the alarm times stay. A changed `baseline_id` in a page or in
`status`, a history that does not continue what is held (a restored root), or no
stored history any more forgets everything held, alarm times included, and joins
again, with one console line. An expired cursor and a gap each write one line.
`no_journal`, `transitions_unavailable` and `unknown_cmd` leave the table live,
and the console says once why there is no history. The console holds at most
10 000 lines; `E` opens the earlier stored entries in the log pager, a page per
press, back to the retained floor. It starts at the oldest keyed line, or just
above the highest key the bound evicted. Past the pager's 10 000 lines a page
drops the pager's newest lines, and the title says so. A press while a page is
read rings the bell. Each page carries the history token and is checked as a
followed page is; on a mismatch the console says so and the pager shows the log.
The alarms column counts a job's `MUST_START_ALARM` and `MUST_COMPLETE_ALARM`
entries whose `at` is at most 24 hours before `status.engine_now`; such a job is a
problem. Alarm times exist only while `engine_now` is known: a `status` without it
drops them, and none is collected meanwhile. A scan has an anchor: everything at or
below it is the scan's, everything above it the follow's. It reads each alarm
transition backward from the anchor, the anchor's own row included, until an entry
is older than twice the window, within 2000 rows and 8 requests. A followed alarm above the anchor adds its time. The join's scan is
anchored at the join point. When `engine_now` becomes known, the first time or
again after a `status` without it, or steps back by more than the window against
the latest one seen since the last scan, one scan anchored at the follow cursor
rebuilds the times, with no second join. A scan cut by its bound, a scan that read a
gap, or a followed page with a gap marks the alarm part of Problems incomplete until
the next scan. No gap is dated by entry times: an entry's `at` is the time the engine
stamped on its event, not the time it was stored. A gap below where every scan
stopped is never read. What the mark means: a gap holds seqs whose entries are
unknown, so an alarm may be there. On a root upgraded in place the gap of the
earlier build's records stays in what a scan reads, and the mark stays on, until an
alarm of each kind (`MUST_START_ALARM` and `MUST_COMPLETE_ALARM`) older than twice
the window is stored above the gap, where both scans stop, or retention prunes the
gap. After a prune an attached viewer keeps the mark until its next scan; a new
viewer scans at its join. A `status` without `engine_now`
marks the alarm part unavailable. An alarm is dated by its deadline: after a stall
or outage longer than the window, an alarm raised late for an old deadline is not
in Problems, and it can keep a viewer that joins then from seeing a different,
recent alarm.
Below the trigger lines, job details show `scheduler refusals: N (run K)`. The
popup opens first and fills N in when its read ends, on a connection of its own, so a stalled read holds neither the popup nor the keys. It
reads the job's stored entries, newest first, with no transition filter, within
2000 rows and 8 requests, until the entry that opens the run: the status entry
that carries the run's number, which only a run's opening and `START_REFUSED`
carry (DL-537). An entry of a later run, one that opened after the status answer,
is passed over. The popup takes its row, the read header and the history token from
one answer, its own `status` read, whose `history` names the store's history; it
reads no field of the viewer. It opens at once and says the total is loading. Every
page carries that token, and the total is exact only when every page (a) comes under
that header, (b) reports that token as its `history` and (c) reports it continuous
through the page's own watermark, and holds no entry the server cut to fit. Any
other page, a refusal of any code, a transport failure, a malformed answer, or a
`status` with no `history` (an older engine), makes it `unknown`. The total is read
once, when the popup opens, and `unknown` stays until the popup is opened again;
the loading line is always replaced, and exact zero reads `0`. A popup opened right after an engine restart
is exact, since it does not wait for the viewer to follow. A popup that closes, and a pager
that is released, cancel the read in flight, and the reads connection starts the
next exchange fresh. It counts the run's scheduler-origin
`START_REFUSED` entries, the first refusal included. QUE_WAIT refusals count
separately from refusals of the preceding run; queued details show
`scheduler refusals: N (queued)`. Completion retains the run's count; a new run
starts at zero. The total is the same across an engine restart. It is exact when
the opening is reached with no gap above it in what was read; a gap below the
opening is never read. Past a bound, at the retained floor first, or at an earlier
run's entry first (a start stored with no number), it reads `at least N`. A total
that is not exact and is zero, or one whose pages span two histories, reads
`unknown`.
`query transitions`, `query trace` and rehearsal output list every refusal.

`dsl41 run --ui` starts the engine and attaches the TUI in the terminal, and
that terminal owns the run. `dsl41 ui --socket <path>` attaches the same app
to an engine already running, from another terminal; quitting detaches the
viewer and leaves the run alone. The footer says which: `q` reads "stop
run" and confirms under `run --ui`, "detach" under `dsl41 ui`. A crashed
TUI exits non-zero in both postures (DL-187).
A hidden `dsl41 ui --web-principal <JSON>` option sets the UI's person (DL-499).
Its `ControlClient` wraps every request and subscription in `as`.
The actor text is `app/<user>`.
The header's subtitle names that person in place of the socket path, as
`app/<user> (<roles>)`: the roles the web tier stated, sorted (DL-510).
[Access §9](access-model.md#9-the-web-tier)
owns validation and the one-request scope. `run --ui` takes no such option.

`dsl41 serve --socket <path>` wraps textual-serve around the same app. Web
posture (E3): textual-serve ships no auth. Deploy it behind a reverse
proxy or an SSH tunnel; the README's deployment notes show both, and
`docs/access-model.md` §9 is the web tier. dsl41 builds no web
authentication of its own.

`runner_web.serve_people` is the person-aware
service behind a site proxy. It calls the site's lookup in a thread and
uses the pinned textual-serve application on a Unix socket (DL-499).
The [deployment recipe](deploy.md#serve-people-behind-the-authenticating-proxy)
gives its trust boundary and limits.

Scope fence (DL-42): the dashboard of *meaning* — conditions, boxes,
explain, sendevent — is dsl41's and lives here.

## 12. Non-goals

The non-goals: HA/clustering, and remote machines or agent fabric. Access
control is not a non-goal: `docs/access-model.md` (DL-146) puts three tiers
at the perimeter, and the core stays authz-free.
Also the refused extended-calendar residue (standard calendars are honored,
DL-56; the SEM-36..39 extended-calendar freeze is interpreted, DL-57; open
composition corners run on pinned defaults, DL-59; only doc-defective
tokens stay materialize-on-a-live-instance).
Also retries in play and rehearse, and BOX/FW retries (DL-485).
Also non-child orphan adoption and reattachment to jobs after engine death
(E4, DL-424).
Mail and pager integrations remain site-owned. The optional best-effort status
hook is §4's notification boundary (DL-446); delivery guarantees and durable
alarm delivery are non-goals. An alarm is never a store record of its own.
Also per-run cgroup or scope containment: a stated limit, not a hardening to
build, and no `--scope` option exists (§6a, DL-403). Also any guard over what a
command leaves behind after it ended: no leak check, no warning and no held
attempt (DL-576). The next engine start's one scan ends what carries the run
root's marker, whatever left it; it is the clean-up after anything abnormal,
not a guard (§7, DL-580).
Resource/load management is single-node (DL-50): the oracle honors it as
capacity buckets, and preflight refuses the unmodelable. Out of scope:
DEPLETABLE replenishment (mid-run `update_resource` = SEM-16), and
cross-node resource coordination (covered by the foreign-machine refusal;
a distributed concern, DL-49).

## 13. Testing — bisimulation is the acceptance gate

1. **Bisimulation**: every SEM trace test is parametrized over
   Oracle-direct and Engine(VirtualClock, FakeAdapter). Traces must be
   identical. This is equivalence tier c between simulator and executor,
   and it reuses the oracle's whole fixture corpus. It is the engine's
   definition of done.
2. **Hypothesis**: random event scripts (the oracle's strategies) run through
   both paths with the same property. The suite also compares feed-only
   and advance+feed timer schedules.
3. **Store**: replay reproduces the trace (property test). Crash-recovery
   integration test: real sleep jobs, SIGKILL the engine, resume, assert
   reconciliation records and terminal states.
   The lifecycle tier lives or dies on its failure matrix. Thus the
   wrapper suite tests kills at every phase boundary, not
   only mid-run. The boundaries:
   before/after spawn.json, after fork before exec, after wait
   observation before status write, and after status write before reap.
   They also test
   ENOSPC on the runs dir, a stale control socket, pid reuse (spoofed
   spawn.json), and a simulated reboot (boot_id flip).
4. **Preflight**: trigger/non-trigger fixture pair per rule.
5. **Adapters**: pgid kill, append semantics, profile sourcing. Also the
   FW watcher over a tmpfile that grows to stability.
6. **TUI**: pure view tests over the parser and the control client, plus
   textual pilot tests that press the keys — operator verbs, navigation,
   details, triggers, pane geometry, the log pager. There is no visual
   snapshot suite.

## 14. Module layout

The house layout is flat, with no `runner` subpackage.
Sibling modules own separate responsibilities. Each module owns one seam (DL-74, DL-78);
the entry that built a module documents it. Nothing is re-exported: every import site names the module that owns the symbol, so
the split cannot decay into a second name for one file.

- `runner.py`: the §4 engine loop.
- `status_hook.py`: the §4 site notification worker and independent failure helper (DL-446).
- `runner_control.py`: the §10 control plane, the socket server, its wire
  vocabulary, and both clients; frozen in `docs/control-protocol.md`, the
  control contract.
  The server owns its own file (DL-78): every query handler is a pure
  projection, and what it shares with the loop is the loop's *task*, not
  its single-writer invariant.
- `runner_clock.py`: the §9 clock domains, plus `EngineError`, which every
  runner module above it raises.
- `runner_codes.py`: the stable codes of the control protocol's `ok: false`
  answers and the append-only set a rejected decision stores (DL-272). It
  imports nothing from dsl41 and sits below `runner_clock.py`, at the
  bottom of the import graph.
- `job_timer.py`: the §5 recurrence calculation from a detached trigger (DL-590). It
  shares SEM-35 time-zone resolution and naive-UTC conversion with the oracle
  through `timezones.py` (DL-163).
- `runner_scheduler.py`: immutable compatibility pins for Python callers.
- `runner_adapters.py`: the §6/§6a adapter contract and every adapter.
- `runner_journal.py`: the §7 store records, wire projection and replay (DL-428).
- `runner_preflight.py`: the §8 rules.
- `runner_wrapper.py`: the §6a Tier-0 shim, stdlib-only with no third-party
  imports; its dumbness is a correctness property.
- `runner_procid.py`: the process-identity helpers the wrapper uses,
  stdlib-only for the same reason (DL-72).
- `runner_tui.py`: the §11 TUI (guarded textual import).
- `job_filter.py`: the §11 filter line's reader, with no textual import (DL-511).
- `match_bound.py`: the §11 processor-time limit on a person's pattern, with no
  textual import (DL-514).
- `console_words.py`: the §11 event console's verb and status tables and the completion
  of a half-typed line, with no textual import (DL-516).
- `pane_layout.py`: the §11 sizes of the three splits and their limits, with no textual
  import (DL-520).
- `runner_startup.py`: taking possession of a run root: genesis, resume and
  the recovery barrier (DL-433). It prepares the catch-up steps that
  `runner.py` runs.
- `runner_admission.py`: the one admission order (§7, DL-428).
- `runner_ledger.py`: one engine per run root: the lock and the version
  pins (DL-99).
- `runner_history.py`: the offline `dsl41 runs` projection (DL-113).
- `runner_access.py`: the control-socket access perimeter
  (`docs/access-model.md`).
- `runner_config.py`: the runtime profile, the engine settings and the
  configuration row (DL-424).
- `runner_environment.py`: the job environment and the stream-path resolver (DL-447).
- `runtime_policy.py`: the execution policy: shell, profile, stream mode, kill
  signals, `ulimit` and the §8 attribute refusals (DL-492).
- `runner_web.py`: the person-aware browser service of §11 (DL-499).
- `start_refusals.py`: the scheduler refusal counts that §9 and §11 show.
- `display_time.py`: the host-local display time of §11 (DL-473).
- `runner_store.py`: SQLite transactions, configuration rows and snapshots (DL-428).
- `runner_archive.py`: the archive database and its worker, verified copies
  of the rows retention prunes (DL-545).
- `runner_transitions.py`: the start's settling of the transition rows and the
  `transitions` query's request and answer (DL-536).
- `runner_runs.py`: the `history` query: a job's past runs, one page folded from the
  history index (DL-540).
- `runner_attempts.py` and `runner_stops.py`: interruption plans, stops through the wrapper and a restart's cleanup (DL-429, DL-576).
- `engine_charts.py`: attempt and engine lifecycle declarations (DL-426).
- `reload_update.py` and `runner_update.py`: update declaration and wiring (DL-432).
- `main_config.py`, `reload_plan.py` and `cli_reload.py`: main config,
  captured candidates, `reread` and `update` (DL-437).
- `reload_diff.py`: the catalog diff and the catalog hash.
- `reread_worker.py`: the separate interpreter that prepares a candidate (DL-463).

The CLI keeps one module per domain (DL-137). `cli.py` builds the app and
registers every verb; `cli_common.py` holds the shared options and exit-code
readings, and `cli_compile.py` the compiler verbs. The runner and its
estates use these:

- `cli_run.py`: `run`, `rehearse`, `journal`, `runs`.
- `cli_control.py`: `sendevent`, `off-hold-all`, `ui`, `serve`,
  `query`, `engine stop`.
- `cli_reload.py`: `reread`, `update`.
- `cli_output.py`: the focused text of `query status`, `reread` and `update` (DL-482).

## 15. Open questions (E-series)

The house rule applies: implemented defaults are marked `# PENDING: En` in
code. None is guess-resolved. A settled entry keeps its token and states
its rule, with the entry or section that holds it.

- **E4** — on the tethered path, engine death terminates jobs and resume
  uses §7's reconciliation ladder (DL-41a, DL-424). No supervisor
  reattaches to running jobs (DL-424; DL-48, DL-396).
- **E5** — a failing site or job profile exits the whole script with the
  profile's status (§6, DL-492). Vendor parity remains unverified [?].
- **E6** — FW steady-size semantics are the `fw-existence` switch (§8a,
  DL-258, DL-461): default `stable`, two stable polls (exact-path size or wildcard
  five-field samples, retained for the rest of a sampled attempt under DL-467 and DL-566);
  `immediate` applies only to the original first poll of a job
  with no positive `watch_file_min_size`. The default
  `watch_interval` stays open [?]: the "watch_interval Attribute" page
  (AutoSys 24.2) gives "Default: 60", but on an agent, "Define a File
  Watcher Job" says a job with no watch_interval checks the file every 30
  seconds. The configurable default stays 60 s until a decision
  resolves that disagreement (DL-250, DL-469).
- **E7** — an interrupted attempt follows §7, including a missing record
  (DL-424, DL-433). Only an unobserved exit outside that rule uses FAILURE
  with cause `exit_status_unobservable`. TERMINATED is reserved for kills
  that actually happened. The vendor's "Lost Control" is the same
  verdict: a job whose PID the agent can no longer find, and whose exit
  it never recorded, fails with a JOBFAILURE alarm (KB 11501, DL-226). If
  an estate shows t()-conditioned recovery paths that are intended to
  fire instead, revisit this default.
- **E8** — verdict for an EXTERNAL signal death (the wrapper records
  `signaled`, the engine is alive, no oracle kill decision: segfault,
  OOM kill, operator `kill -9` of the command). Default: TERMINATED,
  uniform with the DL-41a recorded-signal reading. The vendor's status
  definition lists "you issue the kill command (UNIX)" among the
  situations that make a job TERMINATED, beside the KILLJOB event, the
  job_terminator and the maximum run time (TechDocs, AutoSys 12.0 and
  24.1.01, System States > Status), and its scheduler KillSignals page
  says the default `2,9` "usually" returns TERMINATED (DL-226). The
  operator-kill case is therefore documented. `# PENDING: E8` stays for
  what is not: the mechanism "usually" leaves open, recorded intent
  versus wait status, which the trap live test discriminates
  (KILLJOB against a command that traps INT and TERM and exits 0,
  `docs/live-instance-runbook.md`). The test reads the mechanism only
  when the agent's first kill signal is INT or TERM; the System Agent's
  `oscomponent.killsignals` default is 9 (DL-226). Also open are the
  signal deaths no operator sent (segfault, OOM kill). If a live instance marks those FAILURE
  (128+signum through the SEM-09 boundary), t()/f() routing flips
  (DL-44). KB 230562 (DL-58) shows a spawn-path signal-9 abort as
  agent-level FAILED: spawn-time, no PID ever existed, not the mid-run
  kill.
- **E9** — scheduler slots missed across downtime (DL-45, DL-591). RESUME
  records count, first and last slot through its downtime floor, before delivering
  later ticks. Same-floor restart does not count them twice. The RESUME logical
  stamp, ordinary admission bound, and observed downtime floor are separate.
  A live stall delivers eligible pending slots with their original due instant.
  The stderr summary omits iced jobs and already armed held jobs (DL-476, DL-483).
  AutoSys outage behavior remains unverified [?].
- **E10** — schedule interpretation defaults (DL-45, DL-155, DL-260). The
  no-timezone clock half is [V]. Jobs without a per-job `timezone` read
  their times in the run-level `--timezone` base zone, with UTC as the
  default. The vendor uses the AutoSys server's zone, which a migrated
  estate must set explicitly: "The start event for jobs with time-based
  starting conditions that do not specify a time zone is scheduled based on
  the time zone under which the scheduler is running" (TechDocs 12.0.01,
  timezone attribute page). The oracle exposes the same rule as a
  `default_tz` constructor knob; with none set, the engine clock plays the
  scheduler's zone. The DST half is the `dst-start-times` switch (§8a,
  DL-260): the vendor's rules are the default, and the PEP 495 fold=0
  reading is selectable. The rules apply to the change shape DL-249
  detects; other shapes keep fold=0 under both values, which is unverified,
  and the register carries it. Calendar row times (E11) keep fold=0 too.
  One half stays open [?], behind its `# PENDING: E10` marker in
  `job_timer.py`: absent `days_of_week` = every day.
- **E11** — a `run_calendar` job with neither `start_times` nor
  `start_mins` is a valid vendor shape (DL-56, DL-58). It fires at the
  calendar row's own time of day, and at 00:00 when neither the row nor the
  job supplies a time; job-level `start_times` override row times (§5).
  Vendor staff gave the worked examples in thread 734033. An exhausted
  calendar makes the job dormant (DL-56); the vendor logs
  `CAUAJM_W_10119/10120` for it (DL-58). The vendor's 365-day
  materialization horizon (KB 14195) drops a yearly job whose next
  occurrence lies more than 366 days out (KB 442457); the generator
  computes occurrences directly and does not.
- **E12** to **E15** — not open: HA is a non-goal (§12, DL-189).
- **E16** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E17** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E18** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E19** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E20** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E21** — outside the engine contract; see DL-424 for the period,
  seal and follower exclusions.
- **E22** — whether a migrated estate expects parity with the vendor's own
  run-history surface (`autorep -r`, and the average-run-time notion
  behind its runtime alarms). A dossier question with a citation sweep in
  front of it [?] (DL-230).
- **E23** — a release converts the previous state's cleanly stopped root at
  its start, from that state's last snapshot; other state-version changes
  require drain and a fresh root (DL-424, DL-601; protocol-evolution §4).
- Inherited from the oracle: Q3 (SEM-32 arm-and-wait, DL-58; the Q3c
  box-arm-scope residue is oracle-side). Q4 retries remain unmodeled in
  play and rehearse (DL-485). The runner implements the
  documented oracle defaults and adds no new switch. The §10 status
  response carries the `armed` latch per job (DL-54).
- Inherited from the dossier (DL-57, DL-58): Q8b/Q8c/Q8d, the remaining
  extended-calendar generation corners, each a pinned deterministic
  default in `autocal.py` (`# PENDING: Q8x`). Refusals apply only for
  doc-defective tokens (DL-59). Q8a and Q8e are settled by citation
  (DL-58). Q9 is settled at the [F] tier (DL-60): the export format is
  pinned in SEM-36, and both record spellings are accepted on input. The
  other corners are open; a live autocal date-set diff settles them
  (docs/live-instance-runbook.md has the protocols).

Citation pointers:

- DL-102 — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- DL-106 — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- DL-118 — admission identity and transaction order are defined in §§4 and 7 (DL-428).
- DL-130 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- DL-133 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- DL-134 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- DL-136 — retained run history and replay are defined in §7 (DL-428, DL-432).
- DL-138 — the dialect reset is defined in protocol-evolution §8; current recovery is §7.
- DL-141 — retained run history and replay are defined in §7 (DL-428, DL-432).
- DL-144 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- DL-151 — retained run history and replay are defined in §7 (DL-428, DL-432).
- DL-156 — retained run history and replay are defined in §7 (DL-428, DL-432).
- DL-224 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- DL-315 — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- DL-89 — admission identity and transaction order are defined in §§4 and 7 (DL-428).
- DL-90 — admission identity and transaction order are defined in §§4 and 7 (DL-428).
- DL-96 — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- PR-07 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- PR-33 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- PR-34 — FW evidence and completion recovery are defined in §§6–7 (DL-129).
- PR-34a — FW evidence and completion recovery are defined in §§6–7 (DL-129).
- PR-36a — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- PR-42 — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
- S6a — dispatch and restart are defined in §7 (DL-425, DL-428, DL-433).
- S6c — the excluded period and supervisor rules are defined by DL-424; current recovery is §7.
