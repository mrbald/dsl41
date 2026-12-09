# Write an estate for rollout

This page is for the job author who writes an estate or brings an AutoSys estate in.
It takes you from JIL or the Python DSL to checks, the estate manifest, the rollout handoff and the interruption contract every job meets.
The rest of your track is under **Job author** in the
[README's Documents section](../README.md#documents).

## 1. Write JIL or use the Python DSL

Write JIL files directly, or write a Python module whose `estate()` function returns a `CatalogBuilder`.
Every job in hand-written JIL needs `job_type`: `c` for CMD, `b` for BOX, or `f` for FW.
The DSL sets this attribute.
The DSL uses the same pipeline: it emits JIL, parses it, and lowers it into a catalog.
`dsl41 build` turns the module into a JIL file.
The main config can select JIL and trusted Python modules together.
Preparation renders each module to captured JIL; the engine runs those bytes ([§6](#6-hand-over-for-rollout)).

This example declares a nightly box with three jobs.

```python
from dsl41.dsl import CatalogBuilder


def estate() -> CatalogBuilder:
    b = CatalogBuilder()
    b.machine("prod1")
    with b.box("nightly"):
        b.job("extract", command="/opt/etl/extract.sh", machine="prod1")
        b.job("transform", command="/opt/etl/transform.sh", machine="prod1")
        b.job("load", command="/opt/etl/load.sh", machine="prod1")
    b.sequence("extract", "transform", "load")
    return b
```

`machine()` declares a machine record.
`job()` declares a job with JIL attribute names as keyword arguments.
`box()` makes jobs declared inside its context members of that box.
`sequence()` gives each follower a condition on the preceding job, using `s()` by default.
`parallel()` can fan out from `after` and join with `then` or `then_any`.
`mutex(*names)` takes job names as separate arguments and adds pairwise bare `n()` guards.
Call it after `sequence()` or `parallel()`.
`contend()` assigns a shared resource group to the named jobs.
`global_()` declares a global.
`resource()` declares a resource.
`xinst()` declares an instance.
`calendar()` declares a calendar.
`cycle()` declares a cycle.
`extended_calendar()` declares an extended calendar.
Write conditions as strings using [§3](#3-write-conditions-with-explicit-grouping).
`sequence()` and `parallel()` refuse to replace an existing condition.

Inside `estate()`, you can add a file watcher:

```python
b.job(
    "INBOX_FW",
    job_type="f",
    machine="prod1",
    watch_file="/tmp/inbox.ready",
    watch_interval=1,
    watch_file_min_size=1,
)
```

`dsl41 build` imports the module, which runs its code, so use it only on modules you trust.
It lowers the JIL through the compiler before it writes.

1. Save the example above in your own file named catalog.py.

2. Write the JIL.

   ```sh
   dsl41 build catalog.py -o jobs.jil
   ```

3. In CI, fail when the checked-in JIL is stale.
   This step prints a diff, exits `1` on a difference, and writes nothing.

   ```sh
   dsl41 build catalog.py --check jobs.jil
   ```

`dsl41 build` exits `2` when the module cannot be imported or has no `estate()`, when `estate()` raises or returns something else, when the JIL does not lower, when a `--param` does not fit the module's `Params`, or when a file cannot be read or written.

An estate of several JIL files can be a package with one module per file (DL-418).
Its `__init__.py` composes the modules in the manifest's `files` order:

```python
from dsl41.dsl import CatalogBuilder

from . import calendars, eod


def estate() -> CatalogBuilder:
    files = {
        "calendars.jil": calendars.estate(),
        "eod.jil": eod.estate(),
    }
    return CatalogBuilder.compose(files)
```

`dsl41 build estate --out .` writes `calendars.jil` and `eod.jil`, and `dsl41 build estate --check .` compares both.
The estate lowers as one catalog, so a job in `eod.jil` may name a job in `calendars.jil` in its condition.
A job declared in two files is refused.
Then use the [checks in §4](#4-check-the-estate).

The [examples index](../examples/README.md) links the worked estates.
For JIL, start with [Nightbank](../examples/nightbank/README.md).
The [file-processing exercise](../examples/file_processing/README.md#1-variables-the-estate-and-the-first-deliveries)
shows how its Python command takes site settings and generates JIL.

### 1.1. Add file processing to an estate

`add_file_processing_jobs` adds two command jobs to a builder that already has a file watcher.
The archiver moves each inbox delivery into the root's object store and records it in the ledger.
The processor passes each archived file to your handler and records the outcome.
[The file-processing README](../examples/file_processing/README.md) states the protocol and its limits.

```python
from dsl41.file_processing_dsl import add_file_processing_jobs

worker = ["/opt/site/venv/bin/python", "-m", "dsl41.file_processing_worker"]
common = ["--root", "/srv/fp", "--processor-id", "invoices-v1"]
add_file_processing_jobs(
    b,
    inbox_watcher="INBOX_FW",
    machine="prod1",
    archive_argv=[*worker, "archive", *common],
    process_argv=[*worker, "process", *common, "--handler", "invoices.handler:make"],
)
```

| Job | Condition | Command role |
| --- | --- | --- |
| `ARCHIVER` | `s(INBOX_FW)` | `archive` |
| `PROCESSOR` | `s(ARCHIVER, 0)` | `process` |

The call refuses with a `ValueError`, and adds neither job, when:

- `inbox_watcher` does not name an FW job already in the builder;
- an argv list is empty;
- a job name is taken, or the two names are equal;
- the call is inside a `box()` context;
- `archiver_attrs` or `processor_attrs` sets `job_type`, `box_name`, `machine`, `command`, `condition`, `name` or a statement verb such as `insert_job`, at the top level or inside `passthrough` or `annotations`;
- a name, an argv element or an attribute is one the builder refuses, such as a name with a space or an argv element with a newline.

Pass other JIL attributes, such as `owner` or `std_out_file`, in `archiver_attrs` and `processor_attrs`.
`archiver=` and `processor=` rename the two jobs.

On the host, each job's `command:` is the argv joined with shell quoting:

```text
/opt/site/venv/bin/python -m dsl41.file_processing_worker archive --root /srv/fp --processor-id invoices-v1
/opt/site/venv/bin/python -m dsl41.file_processing_worker process --root /srv/fp --processor-id invoices-v1 --handler invoices.handler:make
```

The command needs dsl41 and your handler's module installed in that Python environment, and no checkout.
`MODULE:FACTORY` names a callable that takes the root as a `Path` and returns the handler.
`--order oldest` and `--batch all` are the defaults and the production policy.

| Worker exit | Meaning |
| --- | --- |
| 0 | The selected snapshot completed. |
| 1 | The run stopped; the ledger holds the reason, or stderr does for a busy ledger. Exit 1 also covers a Python without dsl41 and any uncaught error; the ledger then holds no reason, so read stderr. |
| 2 | The command line or the handler could not be loaded; nothing ran. |
| 65 | A refusal: corrupt, inconsistent or unsupported state for an operator. |
| 75 | The role's lock was busy; nothing ran. |

The helper adds no timer and no rearm.
How the jobs run again is your choice: [the contract's activation ruling](../examples/file_processing/CONTRACT.md#activation-is-external-owner) lists the options and the zero-lookback edge.

### 1.2. Run a job again after each success

Three lines, beside `date_conditions: 1` and `days_of_week: all`, make a job that runs again after each success and stays down after a failure or a kill:

```text
insert_job: POLL_C
job_type: c
command: /opt/site/bin/poll
machine: prod1
date_conditions: 1
days_of_week: all
start_mins: "0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,56,57,58,59"
condition: s(POLL_C)
status: SUCCESS
```

- `start_mins` with every minute gives the job a tick each minute. A tick starts the job when its condition holds.
- `condition: s(POLL_C)` holds while the job's last end is a success.
- `status: SUCCESS` makes the job's row in SUCCESS, so the condition holds before the first run.

What the job does:

- After a success, the next minute's tick starts it again. Its own end starts nothing.
- A tick while it runs does nothing, so after a run longer than a minute the first tick after its end starts it.
- After a failure, or a kill that ends it TERMINATED, the condition is false. Each tick only arms the job, and it stays down.
- `dsl41 sendevent FORCE_STARTJOB --job POLL_C --socket RUN_ROOT/control.sock` runs it again, and after that run succeeds the next tick starts it.
- `dsl41 sendevent CHANGE_STATUS --job POLL_C --status SUCCESS --socket RUN_ROOT/control.sock` makes the condition hold again. A tick that armed the job after the failure starts it at once; otherwise the next tick does.

The `status:` line takes effect only when the job's row is made: on a fresh run root, or when an update adds the job.
An update that adds the line to a job that exists changes nothing for that job (SEM-24, DL-533, DL-561).
The seeded row has no end time. A bare atom such as `s(POLL_C)` and a `9999` lookback read its status. A finite or zero lookback, such as `s(POLL_C, 01.00)` or `s(POLL_C, 0)`, reads false until the job's first end.

## 2. Check which constructs dsl41 accepts

Use the [simulation coverage register](simulation-coverage.md) to check a construct's class, effect and refusing site.
Lowering refuses unknown attributes outside the inert allow-list under DL-07.
`--permit-unknown` carries those attributes verbatim.
In Python, `build(permit_unknown=True)` selects that permission.
The [entity contract](ir-design.md#4-ir-f-entities) defines the passthrough routes.
Lowering refuses duplicate job names.
Lowering refuses a job name containing `/` or a NUL byte, or equal to `.` or `..` (DL-494).
Lowering reads a job's name without surrounding closed block comments and refuses a comment with name text on both sides (DL-495).
A marker glued to the name (`j/* c */`) opens no comment and stays part of the name, which DL-494 refuses for its `/`.
`term_run_time` accepts 0 through 527040 minutes; zero means no limit (DL-469).
A main-config engine's stored catalog with an out-of-range value keeps running
and restarting.
Reread refuses that source until its value is corrected.
Lowering refuses an `n_retrys` that is not a whole number; preflight refuses a value outside 0 through 20 (DL-469).
Lowering refuses `std_in_file` and `envvars` on an FW job (DL-32).
Repeated `ulimit` lines on one job are joined with a comma, not refused as duplicates.
At definition time, `status:` accepts the vendor's seven values: INACTIVE, ON_HOLD, ON_ICE, ON_NOEXEC, SUCCESS, FAILURE and TERMINATED (SEM-24, DL-561).
Lowering refuses resource groups using `QUANTITY=ALL` or `VALUEOP`/`VALUE`.
Write whole job definitions rather than `update_job`, `delete_job` or `override_job`.
Hand over changed definitions through [§6](#6-hand-over-for-rollout).
The operational boundary for `deployment-runbook.md` is [DL-424](decision-log.md).

The following accepted JIL inputs request behavior that this release does not
apply (DL-466). Each active job attribute produces one `known-unsupported` warning
at startup and reread, however many jobs set it. It names the job, or for several
jobs their count and the first one (DL-530). Other records warn once per record and
attribute.
Defaults and neutral values stay quiet.

| Record | Attribute | Warns when |
| --- | --- | --- |
| Job | `application` | Nonempty text. |
| Job | `group` | Nonempty text. |
| Job | `machine_method` | Nonempty text. |
| Job | `notification_msg` | Nonempty text. |
| Job | `notification_emailaddress` | Nonempty text. |
| Job | `notification_emailaddress_on_alarm` | Nonempty text. |
| Job | `notification_emailaddress_on_failure` | Nonempty text. |
| Job | `notification_emailaddress_on_success` | Nonempty text. |
| Job | `notification_emailaddress_on_terminated` | Nonempty text. |
| Job | `send_notification` | Explicit true value (`y` or `1`). |
| Job | `min_run_alarm` | Positive integer. |
| Job | `elevated` | True value. |
| Job | `interactive` | True value. |
| Job | `avg_runtime` | Positive integer. |
| Job | `n_retrys` | BOX or FW job with a count from 1 through 20 (DL-469, DL-485). |
| Job | `job_load` | Nonzero load on a job assigned to a pool machine. |
| Machine | Other payload attributes | Nonempty values, except `description`, `node_name` and non-pool `max_load`. |
| Pool machine or member | Other payload attributes | Nonempty values, except `description` and `node_name`. Includes `max_load` and `factor`, even zero. |
| Resource | Other payload attributes | Nonempty values, except `amount` and `description`. |
| External instance | Other payload attributes | Nonempty values, except `description`. |

The payload rows are open-ended rules, not closed lists of attribute names.
Text `0` is nonempty; it does not disable a text attribute or a capacity limit.
Descriptions stay quiet on every record kind, including calendars.
Invalid values and unsupported constructs classified as `refused` in the
[coverage register](simulation-coverage.md) retain their existing errors.
Suppressing a warning does not activate the requested behavior.

A CMD job's `ulimit` sets resource soft/hard pairs in the child before the
shell starts (DL-492). For example, `ulimit: n="64,64"` sets both descriptor
limits to 64. Invalid or unavailable limits refuse preflight; a later
setting failure records `spawn_failed`. A job's `profile` is sourced in the
selected shell after the site profile and before the command. Either
profile's failure stops the whole command with that profile's status.
A profile can lower the child limits. See [launch settings](deploy.md#what-the-main-config-selects).

`alarm_if_fail`, `alarm_if_terminated` and positive `max_run_alarm` feed the optional
[site status hook](runner-design.md#4-engine-loop--single-writer) (DL-469).
The site hook decides whether to alert; false flags retain the events.

Use these SEM entries for a construct's meaning:

| Construct | Contract |
| --- | --- |
| Condition state | [SEM-01: Conditions are latching state predicates, not edges](autosys-semantics.md#sem-01--conditions-are-latching-state-predicates-not-edges-v) |
| Atoms | [SEM-02: Condition atoms](autosys-semantics.md#sem-02--condition-atoms-v) |
| Grouping | [SEM-03: Operators and grouping](autosys-semantics.md#sem-03--operators-and-grouping-v) |
| Lookbacks | [SEM-04: Lookback qualifiers](autosys-semantics.md#sem-04--lookback-qualifiers-v) |
| Ice and lookbacks | [SEM-05: ON_ICE predecessors inside lookback conditions](autosys-semantics.md#sem-05--on_ice-predecessors-inside-lookback-conditions-v) |
| Missing jobs | [SEM-06: Undefined jobs in conditions](autosys-semantics.md#sem-06--undefined-jobs-in-conditions-v) |
| Instances | [SEM-07: Cross-instance atoms](autosys-semantics.md#sem-07--cross-instance-atoms-v) |
| Globals | [SEM-08: Global variables](autosys-semantics.md#sem-08--global-variables-v) |
| Exit codes | [SEM-09: max_exit_success shifts SUCCESS/FAILURE boundary](autosys-semantics.md#sem-09--max_exit_success-shifts-successfailure-boundary-v) |
| Box members | [SEM-10: Box membership and start rule](autosys-semantics.md#sem-10--box-membership-and-start-rule-v) |
| Box completion | [SEM-11: Box RUNNING/completion](autosys-semantics.md#sem-11--box-runningcompletion-v) |
| Box overrides | [SEM-12: box_success / box_failure override](autosys-semantics.md#sem-12--box_success--box_failure-override--with-evaluation-gating-v) |
| Box termination | [SEM-13: Box TERMINATED is sticky](autosys-semantics.md#sem-13--box-terminated-is-sticky-v) |
| Terminators | [SEM-14: box_terminator / job_terminator](autosys-semantics.md#sem-14--box_terminator--job_terminator-vc) |
| Member changes | [SEM-15: Member status changes can ripple upward](autosys-semantics.md#sem-15--member-status-changes-can-ripple-upward-vc) |
| Added members | [SEM-16: Jobs added to a RUNNING box](autosys-semantics.md#sem-16--jobs-added-to-a-running-box-v) |
| Nested boxes | [SEM-17: Deep nesting](autosys-semantics.md#sem-17--deep-nesting-c) |
| Box reset | [SEM-18: CHANGE_STATUS INACTIVE on a box cascades](autosys-semantics.md#sem-18--change_status-inactive-on-a-box-cascades-v) |
| Ice | [SEM-20: ON_ICE](autosys-semantics.md#sem-20--on_ice-v) |
| Hold | [SEM-21: ON_HOLD](autosys-semantics.md#sem-21--on_hold-v) |
| Noexec | [SEM-22: ON_NOEXEC](autosys-semantics.md#sem-22--on_noexec-v) |
| Start events | [SEM-23: FORCE_STARTJOB vs STARTJOB](autosys-semantics.md#sem-23--force_startjob-vs-startjob-c) |
| Initial status | [SEM-24: status: at definition time](autosys-semantics.md#sem-24--status-at-definition-time-v) |
| Time switch | [SEM-30: date_conditions is the master switch](autosys-semantics.md#sem-30--date_conditions-is-the-master-switch-v) |
| Schedule exclusions | [SEM-31: Mutual exclusivity](autosys-semantics.md#sem-31--mutual-exclusivity-v) |
| Start schedules | [SEM-32: start_times / start_mins](autosys-semantics.md#sem-32--start_times--start_mins-v) |
| Run windows | [SEM-33: run_window is a gate, not a trigger](autosys-semantics.md#sem-33--run_window-is-a-gate-not-a-trigger-v) |
| Must times | [SEM-34: must_start_times / must_complete_times are alarms only](autosys-semantics.md#sem-34--must_start_times--must_complete_times-are-alarms-only-v) |
| Job timezone | [SEM-35: timezone](autosys-semantics.md#sem-35--timezone-v) |
| Calendar records | [SEM-36: Calendar definitions: the autocal_asc record model](autosys-semantics.md#sem-36--calendar-definitions-the-autocal_asc-record-model-v) |
| Calendar grammar | [SEM-37: Extended-calendar date-condition keyword grammar](autosys-semantics.md#sem-37--extended-calendar-date-condition-keyword-grammar-v-defective-tokens-) |
| Calendar generation | [SEM-38: Extended-calendar generation: dispositions and adjust](autosys-semantics.md#sem-38--extended-calendar-generation-dispositions-and-adjust-v-core--corners) |
| Cycles | [SEM-39: Cycles](autosys-semantics.md#sem-39--cycles-v) |

`term_run_time` and resources have no SEM entry.
Their rows are in the [control-flow attribute inventory](autosys-semantics.md#5-attributes-with-control-flow-teeth-quick-inventory).

## 3. Write conditions with explicit grouping

For example, write `s(extract) & s(transform, 00.30)` to require both predicates.
The grammar applies to `condition`, `box_success` and `box_failure` values.
The [statement syntax](jil-statement-syntax.md#tokenization-rules) governs the surrounding JIL.

Use a status test such as `s(extract)`, an exit-code comparison such as `e(extract) = 0`,
or a global comparison such as `v(READY) = yes`.
[SEM-02](autosys-semantics.md#sem-02--condition-atoms-v) defines the atoms and their long names.
Keywords ignore case.
Use `&` or `and` for conjunction.
Use `|` or `or` for disjunction.
Both operators have equal precedence and associate from left to right.
Thus `a | b & c` means `(a | b) & c`.
Use parentheses to choose another grouping.
The grammar has no `NOT` operator.
Use status atoms such as `n()` or `f()` to express the required status test.
For `e()` and `v()`, use `=`, `!=`, `<`, `>`, `<=` or `>=`.
Global comparisons use integers when both values parse as integers, and strings otherwise.
Write a cross-instance reference as `job^INSTANCE` and declare the instance with `insert_xinst`.
Escape a colon in a JIL condition's job name as `\:`.
The DSL escapes that colon for you.

Write a lookback after the job name, as in `s(transform, 00.30)`.
The token accepts hours and minutes with a dot or escaped colon, or bare hours.
Write leading hours for sub-hour values; `.30` is invalid.
Status and exit-code atoms accept lookbacks; `v()` does not.
[SEM-04](autosys-semantics.md#sem-04--lookback-qualifiers-v) defines the ranges and the zero and indefinite lookbacks.

## 4. Check the estate

Pass all estate files to each command as one catalog.
You may include `autocal_asc` calendar exports.
Use repeated `-p/--properties PATH` options to resolve `~{$NAME}~` before parsing.
Later properties files override earlier files.
Use the [unknown-attribute policy in §2](#2-check-which-constructs-dsl41-accepts) for loading refusals.

### 4.1. Read lint findings

`dsl41 lint` reports the rule, file and line for each finding.
Use the [L001–L025 and `known-unsupported` rule contract](ir-design.md#9-linter-architecture-findings-not-treatments) for meanings and severities.
The [accepted-input inventory in §2](#2-check-which-constructs-dsl41-accepts)
lists the JIL attributes that produce `known-unsupported` warnings.
`--strict` and `refuse = "warn"` fail on the `known-unsupported` warning; remove the attribute,
or suppress the code with `--suppress known-unsupported` or `lint.ignore = ["known-unsupported"]`.

| Lint exit | Meaning |
| --- | --- |
| 0 | No errors, and no warnings if `--strict` applies. |
| 1 | Errors, or warnings with `--strict`. |
| 2 | dsl41 could not read, parse or lower the input. |

Info findings never change the exit code.
`--suppress L005` removes that rule from the report and exit code.
Repeat `--suppress` or pass comma-separated codes to suppress other rules.
For L023, a job's `timezone` takes precedence over `--timezone`.
`--timezone` defaults to UTC.
`--timezone-map PATH` supplies the site's timezone aliases for L023.

### 4.2. Play the intended night

`dsl41 rehearse` uses the same engine as `run` under a virtual clock with scripted outcomes.
Without `--scenario`, every run succeeds in 0 s.
For the unscheduled `nightly` box in [§1](#1-write-jil-or-use-the-python-dsl), supply a start event.
Save this minimal scenario as `scenario.json`:

```json
{
  "events": [
    {
      "at": "2026-01-15T01:00:00",
      "kind": "STARTJOB",
      "payload": {"job": "nightly"}
    }
  ]
}
```

A scenario event's `at` may carry a zone and is read as UTC when it has none, as `--start` is.
For `STARTJOB`, use `{"job": NAME}` with the job's name as a JSON string.
Choose the job names, event times and `--start` date for your estate.

| Option | Use |
| --- | --- |
| `--scenario PATH` | Supply JSON with optional `adapter` and `events` keys, as in the example above. |
| `--start ISO` | Choose the start instant; the default is the current time in UTC. A value with no zone is read as UTC. |
| `--hours FLOAT` | Set the horizon; the default is `24.0`. |
| `--format text\|summary\|json` | Choose text, trace plus counts and statuses, or a JSON document; text is the default. |
| `--check-cadence` | Compare run counts with computed bounds; report unbounded jobs as unchecked. |
| `--cadence-policy PATH` | Supply JSON shaped as `{"schema_version":1,"policies":{"JOB":{"max_runs":2,"reason":"expected runs"}}}`; requires `--check-cadence`. |
| `--sweep fail` | Replay with each upstream job's first run failing; requires `--check-cadence`. |
| `--sweep flags` | Replay each global's tested values with and without reset; requires `--check-cadence`. |
| `--timezone`, `--timezone-map` | Use the manifest's timezone settings ([§6.1](#61-declare-the-estate-in-estatetoml)). |
| `--semantics NAME=VALUE` | Use the manifest's switches; the [switch contract](runner-design.md#8a-semantic-switches). |
| `--run-root PATH` | Also write the journal there; incompatible with a sweep. |
| `--permit-unknown`, `-p/--properties` | Use the loading options described above and in [§2](#2-check-which-constructs-dsl41-accepts). |

The scenario's `adapter.default` sets `duration_s` and `exit_code` for unscripted runs.
To park a run means to let it start without ever completing.
A null default parks unscripted runs.
`adapter.park` lists jobs to park; `adapter.runs` selects jobs by `job` and `run_number`.
Each selected run sets a duration and exit code, or `park: true`.
An `adapter.runs` entry overrides `adapter.park`, which overrides the default.
Repeat `--sweep` to include both sweep checks.
Cadence checks accept scenario events `STARTJOB`, `FORCE_STARTJOB` and `SET_GLOBAL`.
They park unscripted file watchers.
Check latch effects across days with `--check-cadence` and a longer horizon.
Minimum horizon for that check: `48` hours.

| Rehearse exit | Meaning |
| --- | --- |
| 0 | The estate went quiet: no work remains before the horizon. |
| 1 | The engine or estate failed during rehearsal. |
| 2 | The rehearsal could not start. |
| 3 | The cadence check found deviations. |

Exit `0` does not establish that the night ran as intended.
Compare the summary's trace, run counts and final statuses with the intended runs.

### 4.3. Inspect the graph

`dsl41 viz` draws the dependency graph.
Its default `report` format writes Markdown with a chart per independent workflow.
Check the file-watcher and schedule triggers, condition paths and box membership.
Read the appendices for standalone jobs, assumptions, redesign flags, OR shapes and cycles.
Edges use solid, dashed and thick red lines for E, A and R classes.
The [graph contract](ir-design.md#5-ir-g-derived-graph) defines the edge classes.
The UC backend boundary is [DL-288](decision-log.md), as ruled by DL-424.
Other formats are `chart`, `html`, `html-chart` and `explore`.
Use `-o/--out PATH` to write a file rather than stdout.
The `html` format writes a self-contained offline page.
The `explore` format writes an interactive navigation page.
Use `--collapse-threshold`, `--direction`, `--include-singletons`, `--elk` or `--fixed-scale` to shape output.
Each format accepts only the shaping options it can honor.
`viz` has no `--timezone` or `--timezone-map` option.
It exits `0` after writing output, or `2` for rejected input or shaping options.

### 4.4. Run the checks in order

These commands use `jobs.jil` and the scenario from [§4.2](#42-play-the-intended-night).
The example uses UTC. For your estate, use the engine's zone from the operator.
Add `--strict` where the site requires it; an estate brought in under [§5](#5-bring-an-existing-autosys-estate-in) always lints with `--strict`, the [migration gate](../README.md#lint-a-catalog).
Use [§6](#6-hand-over-for-rollout) to match the rollout profile.

1. Lint the catalog; fix findings and repeat until the exit code passes.

   ```sh
   dsl41 lint jobs.jil --timezone UTC
   ```

2. Rehearse the chosen night using [§4.2](#42-play-the-intended-night).

   ```sh
   dsl41 rehearse jobs.jil --scenario scenario.json --start 2026-01-15T00:00:00 \
       --hours 24 --timezone UTC --format summary
   ```

3. Inspect the graph using [§4.3](#43-inspect-the-graph).

   ```sh
   dsl41 viz jobs.jil --format report -o graph.md
   ```

## 5. Bring an existing AutoSys estate in

`decompile` writes a Python module over the [builders in §1](#1-write-jil-or-use-the-python-dsl), with the `estate()` function that §1 describes.
Its default `--check` calls `estate()` and compares the catalog's canonical hash with the input.
The canonical form is the compiler's normalized representation for comparison.
This check compares canonical form rather than original bytes.
The [fidelity contract](jil-statement-syntax.md#fidelity-tests-normative) defines byte preservation separately.

To keep placeholders, decompile the template without `-p`. This works for
fields that accept unbound tokens, such as `command`.
`--params` adds a `Params` dataclass with one field per placeholder and a
comment naming the attributes it fills. `estate()` with no argument keeps the
tokens. `dsl41 build estate.py --stdout --param HOST=prod1` fills `HOST` for a
local check. For rollout, the main config supplies the properties layers
([§6](#6-hand-over-for-rollout)).
The authority for `estate build` and its `--param` boundary is [DL-413](decision-log.md), as ruled by DL-424.
Decompile refuses a placeholder named as a Python keyword, starting with `__`, or named as a name the module itself uses, such as `str` or `Params`.

Fields such as `start_times` need concrete values during lowering. When a
template uses placeholders there, keep the template and its properties as
source. Use `decompile -p` to convert one concrete variant. Binding replaces
the tokens, so the generated module holds values for that variant.
`--params` and `-p` cannot be combined.

Try the bound variant in a scratch directory.

1. Write a synthetic template and its properties.

   ```sh
   cat > template.jil <<'JIL'
   insert_job: morning
   job_type: c
   command: /usr/bin/true
   machine: localhost
   date_conditions: 1
   days_of_week: all
   start_times: "~{$START}~"
   JIL
   printf '%s\n' 'START=01:00' > sample.properties
   ```

2. Convert the selected variant.

   ```sh
   dsl41 decompile -p sample.properties template.jil -o morning.py
   ```

3. Rebuild and compare against the same bound input.

   ```sh
   dsl41 build morning.py -o rebuilt.jil
   dsl41 equiv -p sample.properties rebuilt.jil --against template.jil
   ```

To build a package with one module per file, give several files and an output
directory. Use the manifest's `files` order when there is one. See [§1](#1-write-jil-or-use-the-python-dsl).

1. Decompile the files.

   ```sh
   dsl41 decompile calendars.jil eod.jil -o estate/
   ```

2. Build the rollout files into one directory and compare them with the
   original catalog. The builder orders attributes its own way and drops comments.

   ```sh
   dsl41 build estate --out rebuilt
   dsl41 equiv rebuilt/calendars.jil rebuilt/eod.jil --against calendars.jil --against eod.jil
   ```

3. Check in the Python package and the generated JIL. Set `[estate]` in the
   rollout config to `include = ["rebuilt/calendars.jil", "rebuilt/eod.jil"]`.
   A rehearsal manifest beside that config uses the same paths in `files`.
   The package writes basenames, so update paths that used to name other
   directories. Ship these checked-in files at the paths the config selects.

4. In CI, run this check on a fresh checkout, before anything rewrites the
   generated JIL. Exit 1 means the rollout files differ from the Python build.

   ```sh
   dsl41 build estate --check rebuilt
   ```

Each module holds its own file's jobs and folds within that file.
A condition on another file's job stays an explicit string.
Decompile refuses two inputs whose names differ only in case, and a box whose jobs are in another file.

1. Decompile the input catalog.

   ```sh
   dsl41 decompile old.jil -o estate.py
   ```

2. Write the JIL from the module.

   ```sh
   dsl41 build estate.py -o rebuilt.jil
   ```

3. Compare the rebuilt catalog with the input.

   ```sh
   dsl41 equiv rebuilt.jil --against old.jil
   ```

The decompiler reports folds and constructs left explicit on stderr.
`dsl41 folds` lists the recognized patterns.
Use repeated `--no-fold CODE` options, or comma-separated codes, to disable folds.
The decompiler leaves unmatched conditions as explicit `job(condition=...)` calls.
It does not fold lookbacks, cross-instance references, exit-code atoms or box overrides.
It also leaves one-way or nested `n()` conditions and `run_window` explicit.
It refuses job names that the builder cannot express.
The decompiler exits `0` after writing the module.
It exits `1` when its check differs, but still writes the module.
Report that difference as a decompiler bug.
It exits `2` for rejected input or a decompiler refusal.

`equiv` checks the requested tiers; `--tier all` is the default.

| Tier | What it checks | Limit |
| --- | --- | --- |
| a | Structural equality of canonical form, including schedules. | It compares normalized catalogs. |
| b | Per-job condition logic and the derived graph. | It defers without failing if the state space is too large; it does not check schedules. |
| c | Oracle traces on shared, seeded event scripts. | The oracle has no calendar, so this tier does not check schedules. |

Identical canonical hashes let `equiv` return equivalent without further tier checks.
`--scripts` sets the script count for tier c.
Use `--rename OLD=NEW` and `--case-fold` for a renamed estate.
`-p` applies the same properties to both catalogs.
`equiv` exits `0` when the requested checks pass, `1` for a difference, or `2` for rejected input.
These checks establish their stated comparisons, not live AutoSys equivalence for every event.

Keep production JIL out of the repository and issues.
The [corpus policy](jil-statement-syntax.md#corpus-policy) permits synthetic or documentation-derived JIL only.
`dsl41 minify` writes a de-identified copy that keeps structure.
Read its output before sharing it.
See the [minify instructions](../README.md#de-identify-an-estate-minify) for its refusals.

## 6. Hand over for rollout

Give the operator the checked estate inputs, their source revision, the intended
schedule and outcomes, and every interruption exception in [§6.2](#62-write-every-job-to-survive-interruption).
Use the [checks in §4.4](#44-run-the-checks-in-order) before the handoff.
Agree the properties, environment, timezone, aliases and semantic switches with the operator.

The engine's main config selects the rollout inputs (DL-437).
Its default path is `/etc/dsl41/dsl41.toml`; `--config` selects another absolute path.
The operator owns the engine root and host settings.
For example, this complete config selects the `jobs.jil` from §1:

```toml
format_version = 1

[engine]
run_root = "/srv/dsl41/runs/payments"
as_machine = ["prod1"]

[estate]
include = ["jobs.jil"]
timezone = "UTC"

[lint]
refuse = "error"
ignore = []
```

Relative input paths start at the config's directory.
Place `jobs.jil` beside this example config, or agree absolute input paths with the operator.
The optional `estate.properties` list supplies properties layers in order.
Later layers override earlier ones.
`estate.timezone_map` selects the alias file; `[estate.semantics]` sets the
[switches](runner-design.md#8a-semantic-switches).
`engine.environment` selects a declared `[estate.environments.NAME]` table.
It is required when the config declares environments.
Its properties follow the base layers.
`engine.fw_default_interval_s`, default 60, is the poll interval of a file watcher that sets no `watch_interval` (DL-469; [launch settings](deploy.md#what-the-main-config-selects)).

`estate.include` accepts ordinary globs, with selected inputs compiled in sorted order
as one catalog. Recursive `**` patterns are refused.
A glob that matches nothing is reported, not refused, unless the whole selection is empty.
Check reread's removed list.
A missing literal input path is refused.
An unreadable input, duplicate selection or duplicate job is refused with its origins.
A condition may refer to a job in another selected input.
Select each JIL or Python definition once; do not include a module and its generated JIL together.

Selecting Python executes trusted authoring code during preparation.
The engine prepares in an isolated worker under its startup cwd/environment.
Update captures current generated JIL before applying it (DL-463).
Imported dependencies are not fully tracked.
Use prebuilt JIL from [§1](#1-write-jil-or-use-the-python-dsl) when the handoff needs a reproducible build.

The following checks use the installed candidate config.
The operator supplies access to its paths; a job author can use an agreed absolute
config path in a separate check area instead.
With `--config`, dsl41 refuses positional files and these options with exit 2:
`--manifest`, `--environment`, `-p/--properties`, `--timezone`, `--timezone-map`, `--semantics`, `--permit-unknown`, `--strict` and `--suppress`.
Use `[lint]` for policy and the config for the input files and properties.

1. Check the selected inputs and lint findings.

   ```sh
   dsl41 lint --config /etc/dsl41/dsl41.toml
   ```

2. Rehearse the intended night, using a scenario for these job names as in [§4.2](#42-play-the-intended-night).

   ```sh
   dsl41 rehearse --config /etc/dsl41/dsl41.toml --scenario scenario.json \
       --start 2026-01-15T00:00:00 --hours 24 --format summary
   ```

The main config's lint policy defaults to `refuse = "none"` and `ignore = []`.
`error` blocks unignored errors; `warn` blocks warnings too; info never blocks.
Under `none`, exit 0 can include findings.
Lint exits 1 for blocking findings and 2 for refused inputs.
Blocking findings refuse rehearsal/application. Passive reread reports them beside a diff when compilation succeeds (DL-463).
`dsl41 lint` and `dsl41 rehearse` print every finding.
A main-config start and `dsl41 reread` print a finding whole when its severity is error or the policy blocks it.
They count the rest as `CODE SEVERITY: N findings` and name `dsl41 lint --config PATH` for the full list (DL-483).
For an estate brought in under [§5](#5-bring-an-existing-autosys-estate-in),
set `refuse = "warn"` to apply the `--strict` migration gate in [§4.4](#44-run-the-checks-in-order).
Input, lowering, exception and preflight errors cannot be suppressed by this policy.
A rehearsal output `--run-root` must neither equal, contain nor lie inside the engine root.
Compare the rehearsal's trace, counts and statuses with the intended runs before handoff.

The operator follows [Reload a changed estate](deploy.md#reload-a-changed-estate).
The operator owns engine restarts and host settings.
Reread only reports current inputs and findings. Update rereads and applies them through
the same engine socket, using -S or DSL41_SOCKET (DL-463). No token or consent is required.
Ordinary stopped jobs rerun as the same run or hold under the existing interruption rule.
An update never restarts a box (DL-559). An update that adds, removes, moves or retypes a
box or a box member is applied only when it stops nothing and every job of the touched box
trees is quiet: not queued, starting or running, and with no process left. Otherwise it is
refused `tree_active` and names the jobs in the way; `reread` says so beforehand. Plan
structural changes to a busy tree as stop, update, start. Unchanged jobs keep running.
An edit to `estate.timezone`, `estate.timezone_map`, `[estate.semantics]` or
`insert_xinst` records marks every job changed and can stop every running job.
Affected jobs wait while the engine stops their attempts and applies the plan.
A changed job's replacement uses the new definition and exception set;
a removed job gets no replacement.
[§6.2](#62-write-every-job-to-survive-interruption) defines what follows an interruption.

The authority for `release prepare/apply`, `seal`, `estate quiesce`,
`estate build/diff` and the release-train part of DL-422 is [DL-424](decision-log.md).

### 6.1. Declare the estate in estate.toml

`estate.toml` declares a file list and interpretation for tests and rehearsal
(DL-407, DL-437).
It is separate from the engine's main config in [§6](#6-hand-over-for-rollout).
This example declares four JIL files, a base properties layer and two environments:

```toml
name = "payments"
requires_dsl41 = ">=1.13"
files = ["calendars.jil", "global.jil", "eod.jil", "reports.jil"]
properties = ["base.properties"]
timezone = "UTC"

[semantics]
# NAME = "VALUE", one line per switch the estate sets

[environments.prod]
properties = ["prod.properties"]

[environments.uat]
```

| Key | Required | What it holds |
| --- | --- | --- |
| `name` | yes | The estate's name; dsl41 does not use it. |
| `requires_dsl41` | no | The lowest dsl41 version the estate needs, as `">=X.Y"` or `">=X.Y.Z"`. |
| `files` | yes | The catalog files, in command-line order. |
| `properties` | no | The base properties layers; a later layer overrides an earlier one. |
| `timezone` | no | The base zone; UTC when omitted. |
| `timezone_map` | no | The site's timezone alias file. |
| `semantics` | no | A table of the [semantic switches](runner-design.md#8a-semantic-switches), each `NAME = "VALUE"`. |
| `environments.NAME.properties` | no | Layers applied after the base layers for environment `NAME`. |

Use the file order consistently; it participates in the catalog hash.
Every named path is relative to the manifest, in normal form: no `.` or `..` part,
no `//`, and no `/` at either end.
Each names an existing file under the manifest's directory.
A `.py` path is refused here; render it with `dsl41 build` first (DL-410, DL-413).
Unknown keys and duplicate paths within the files or the selected properties layers are refused.
`requires_dsl41` accepts only `>=` and compares leading version integers;
a pre-release or dev build of X counts as X.

When the manifest declares environments, choose one with `--environment`.
An undeclared environment is refused.
An empty table such as `[environments.uat]` selects only the base layers.
Repeated `-p/--properties` options add site layers after the manifest's layers.

For this example, put the manifest and all its named inputs under `/work/payments`.
Choose a minimum version supported by the installed runtime before checking it.

1. Lint the declared catalog with the base properties and UTC.

   ```sh
   dsl41 lint --manifest /work/payments/estate.toml --environment uat
   ```

2. Rehearse it with a scenario for its job names and the intended night.

   ```sh
   dsl41 rehearse --manifest /work/payments/estate.toml --environment uat \
       --scenario scenario.json --start 2026-01-15T00:00:00 --hours 24 --format summary
   ```

`lint`, `rehearse`, `viz` and the explicit-manifest form of `run` accept
`--manifest` with `--environment`.
The manifest path must be absolute.
Do not combine it with positional files or command-line timezone, timezone-map or semantics options.
`viz` uses the file list and properties, with no timezone options.
A manifest refusal exits 2 before work begins.
The `--manifest` expansion rule is [DL-422](decision-log.md); DL-424 rules its excluded verbs.

### 6.2. Write every job to survive interruption

Write each command so repeating an invocation after a kill leaves the result of one invocation.
A **run** is the job invocation the scheduler or operator starts.
An **attempt** is one launch of that run's command.
An interruption can cause another attempt of the same run automatically (DL-424).

For example, a report command can write a temporary file and rename it at the end:

```sh
make_report > /data/out/report.csv.tmp && mv /data/out/report.csv.tmp /data/out/report.csv
```

A kill before `mv` leaves the temporary file; the replacement attempt overwrites it.
The rename is atomic when both paths are on one filesystem.
Appending without an invocation marker is unsafe:

```sh
extract_rows >> /data/out/ledger.csv
```

A replacement can append rows already written by the interrupted attempt.
Use a durable invocation key to prevent duplicate database writes, messages and other side effects.
A checkpoint is sufficient only if resuming it also prevents duplicate effects.

Commands receive these generated variables; `DSL41_SOCKET` requires an engine socket.
`job_env` cannot set any of them:

| Variable | Meaning across attempts of one run |
| --- | --- |
| `DSL41_JOB` | Job name; unchanged. |
| `DSL41_RUN_NUMBER` | Run number; unchanged. |
| `DSL41_SCHEDULED_AT` | Invocation instant in ISO-8601 UTC with `Z`, truncated to seconds; unchanged. |
| `DSL41_ATTEMPT` | Attempt ordinal; changes for each replacement. |
| `AUTO_JOB_NAME` | Exact job name; unchanged. |
| `AUTORUN` | `S-N`: first committed dispatch sequence and current attempt ordinal; changes for each replacement. |
| `DSL41_RUN` | Forensic tag that encodes the attempt's `run_id`, job, run number and engine boot; changes for each replacement (DL-447). |
| `DSL41_COOKIE` | The attempt's process cookie, `<root id>.<run_id>`: the run root's id and the run id, not a path; set on commands the engine observes; changes for each replacement (DL-431, DL-447). |
| `DSL41_SOCKET` | Absolute path of the current engine's control socket; omitted without a socket, including rehearsal (DL-459). See the [AutoSys command equivalents](incident-triage.md#read-the-jobs-state). |

For input and output paths, use [Set stream paths](#set-stream-paths).

Use the first three as the stable invocation key.
Do not use `DSL41_ATTEMPT` or `AUTORUN` to deduplicate the run's work.
Each attempt also has a distinct `run_id` and evidence directory
`runs/<job>.<run_number>/<attempt>/` (DL-429).

An operator stop or engine upgrade drains running attempts.
SIGINT, SIGTERM and `dsl41 engine stop` use that drain.
Engine death ends the running attempts through their wrappers' lifelines;
a host reboot can also leave no exit record.
An update stops the running attempts of jobs it changes or removes while the engine stays up.
KILLJOB, `term_run_time`, terminator cascades and CHANGE_STATUS use the oracle's stop rule;
they do not request an automatic replacement (DL-429).
[SEM-14](autosys-semantics.md#sem-14--box_terminator--job_terminator-vc) defines terminator cascades.

KILLJOB, `term_run_time` and terminator kills send INT, then KILL five seconds
later while the command's group has a live member (DL-462). The command's wrapper
sends them to the group; the engine writes it the list (DL-576). The operator can set
the ordered `engine.kill_signals` list; it must end in KILL and holds at most 64 signals.
`dsl41 sendevent KILLJOB -J job -k 9 --socket PATH` overrides one command and its causal kills.
A list of more than 64 signals is refused, in the configuration and in the request.
Engine stop, drain, parent loss, a restart's cleanup, CHANGE_STATUS terminal statuses,
update stops and the stop before a replacement after an injected INACTIVE keep TERM, grace, KILL.
Your signal cleanup must finish before the next rung.
A kill before launch starts no command. Once the wrapper has its spec, it gets the stop
whether or not it has written its spawn record. A wrapper stuck before it starts the
command holds the attempt until it exits; a drain then ends at its deadline with an unclean
shutdown, see [the attempt limits](blocks/attempts.md#gaps-found).
A stop already recorded remains an interruption even if the command catches a signal and exits 0.
It does not become a successful completion that releases successors.
A command that ended naturally before the stop follows its real outcome through
[SEM-09](autosys-semantics.md#sem-09--max_exit_success-shifts-successfailure-boundary-v).
A spawn failure is FAILURE; a live CMD job retries failing exits when `n_retrys` allows (DL-485).

The [attempt outcome contract](control-protocol.md#5-streaming-verb-subscribe)
and [recovery contract](runner-design.md#7-journal-and-recovery-e1-prod-grade)
govern the evidence (DL-433).
At restart, the engine reads each open command attempt once without waiting for its wrapper.
A missing exit record is an interrupted, unobservable attempt with cause `engine_death`
or its recorded first stop cause.
E7's `exit_status_unobservable` applies only outside the interruption rule (DL-424).
For a job still in the applied catalog whose run is still STARTING or RUNNING:

- an idempotent job gets the next attempt of the same run and invocation;
- a job marked non-idempotent gets FAILURE with cause `interrupted` and ON_HOLD together;
- an interruption at the attempt limit also gets FAILURE and ON_HOLD, with the limit in its evidence;
- unreadable or mismatched attempt records are quarantined and hold the job with evidence.

A removed job, an oracle kill or a run the oracle already ended gets no replacement.
A replacement does not report a failure to the oracle, fail its box or fire a successor condition.
Held FAILURE is a real status; dependent failure conditions can observe it.
The engine starts no next attempt or run while the job's previous attempt remains unsettled.
Before it serves, a restart ends every process carrying the run root's cookie (DL-580).
A scan or a signal that fails there is one line in the log; nothing is held or polled,
and the attempt follows its follow-up rule. It is not record quarantine.
The [status response](control-protocol.md#status-job) shows `attempt` and `interrupted` evidence.

| Bound | Default | Where the operator sets it |
| --- | --- | --- |
| KILLJOB signal interval | 5 s | Fixed; `engine.kill_signals` or `sendevent -k` selects the signals. |
| Ordinary stop TERM to KILL | 10 s | `grace_term_s` in the run root's `engine.toml`. |
| Confirmation after KILL | 5 s | `grace_kill_s` in the run root's `engine.toml`. |
| Attempts per run | 5 | Engine limit; an interruption on attempt 5 holds the job. A CMD job's `n_retrys` raises the limit to `5 + n_retrys` (DL-485). |

The explicit-file or manifest form of `run` accepts `--grace-term` and `--grace-kill`
as overrides for one engine start.
The main-config form takes the graces from `engine.toml`.
Ask the operator for the site's grace and unit stop timeout.

Declare a job that cannot safely repeat in `non-idempotent.toml`:

```toml
[jobs]
"ledger_post" = "posts duplicate ledger entries if interrupted and repeated"
```

Each key names a command job defined in the estate, and each value is a non-empty, one-line reason.
A box, file watcher or unknown job name is refused by L025, whatever the lint policy.
Quote names containing dots.
The default file is beside the main config; `estate.non_idempotent` can select another path.
With a manifest, the file is beside `estate.toml`.
An absent default file means every job is idempotent.
A selected exception file that cannot be read or parsed is refused.
The applied configuration stores the exception set; editing the file alone changes no running policy.
Include exception edits in the reviewed reread/update handoff.

Give the operator a recovery procedure for each marked job.
It must establish whether the interrupted invocation already committed its side effects,
repair or complete them, and explain when another invocation is safe.
After checking the evidence, the operator can use FORCE_STARTJOB to clear the interruption hold
and start a new run (DL-243).
Taking an idle manual job or box off hold leaves it ready for a later STARTJOB.
A release can start work whose ordinary gates already admit it.
[Hold behavior](autosys-semantics.md#sem-21--on_hold-v).
An operator's deliberate new run can repeat business work too; its invocation key is different.

For CMD jobs, `n_retrys` permits failing-exit retries inside the same live run;
only the last try's result reaches conditions, boxes and failure hooks (DL-485).
The applied count when the plan is chosen decides; interrupted tries consume the
same ordinal, and a run never exceeds 25 attempts.
Changing `n_retrys` stops the running try like any definition change; lowering
it holds the job if that try's number is at least `5 +` the new count (DL-485).
BOX and FW jobs, play and rehearse do not retry.
Start times missed during downtime are skipped and reported (DL-45).
A backward wall-clock step holds engine time at its last stamp or admission
frontier; it does not refuse operator inputs or startup (DL-435, DL-493).
Ticks and timers wait for the wall to catch up, with no bound. `status` shows
`clock_hold`, and `dsl41 query status` prints the hold.

Keep the inherited `DSL41_COOKIE` when launching helpers.
A stop reaches the command's process group: its wrapper signals the group (DL-576).
A helper that leaves the group gets no stop signal, and nothing is looked for after the
command ends: a helper it leaves behind runs on with no warning, and the job's next run can
start beside it, until the next engine start ends it.
On Linux, an engine start on a run root with a store ends every readable process carrying
the root's cookie, and a wrapper lost while the engine runs has its attempt's KILLed,
including helpers that call `setsid` (DL-431, DL-580).
A helper outside the group that drops the cookie, becomes unreadable or changes uid can escape it.
The job must stop its own helpers; the unit's control group is the stronger final boundary.
The [wrapper's cookie contract](wrapper-protocol.md#dsl41_cookie-env-variable--the-process-cookie-an-addition)
defines the limits.

The authority for DL-205, DL-390, DL-394, DL-401, DL-416 and the supervisor,
deadman, forced-maintenance, `supervisor-protocol.md` and `site-package.md` references is [DL-424](decision-log.md).
The same ruling covers `--deadman`, `--force=terminate`, `DSL41_DRAIN_S`,
`CMD_GRACE_S`, `MAX_JOBS` and `MAX_GRACE_S`.
Runner E4, E7, E8 and E9 resolve through [§15](runner-design.md#15-open-questions-e-series),
with interruption governed by DL-424 and DL-433.
The process-group limit in DL-403 is governed by DL-576 and DL-580 on Linux.

### Set stream paths

All three command-job stream paths accept `$NAME` and `${NAME}` placeholders
(DL-447). For example:

```jil
std_in_file: $LOG_DIR/${AUTO_JOB_NAME}.in
std_out_file: >$LOG_DIR/${AUTO_JOB_NAME}.${AUTORUN}.out
std_err_file: >>$LOG_DIR/${AUTO_JOB_NAME}.${AUTORUN}.err
```

Prepare the input file before starting the job. Both `AUTO_JOB_NAME` and
`AUTORUN` also work in stdin paths; the resolved input must exist before launch.
`AUTO_JOB_NAME` is the exact job name. `AUTORUN=S-N` uses the logical run's first
committed dispatch sequence `S` and attempt ordinal `N`, starting at 1.
A replacement keeps `S` and increments `N`. `S` is not an AutoSys run number. These identities are unique
within one continuous engine-root history. Fresh roots and restored branches
can repeat them; use separate output namespaces for those roots.

The engine expands each source reference once, literally, before the job's
profile runs. A profile cannot supply a path variable. Ask the operator to
configure path variables through the [job environment map](deploy.md#what-the-main-config-selects).
Relative paths start at the engine's captured startup directory.
There is no recursive, shell, glob or tilde expansion. Commands retain their
shell expansion after profile sourcing; profiles receive no path substitution.
This syntax is separate from the properties placeholders in [§4](#4-check-the-estate).

Missing variables, an empty resolved path, NULs and other dollar syntax refuse
real execution. The reserved attribute variables `__job_name`, `__machine`,
`__run_machine`, `__box_name` and `__max_exit_success` are unavailable in paths.
`watch_file` does not accept dollar syntax.

An output source beginning with `>` truncates or creates a regular file before
each launch; `>>` appends (DL-460). An unprefixed explicit output uses
`engine.std_file_mode`, default `append` (DL-492). Put the path
immediately after the prefix, with no intervening space. `std_in_file` accepts
placeholders but refuses either output prefix. The engine recognizes prefixes
before variable expansion. A `>` introduced by expansion is literal. Use
`./>name` or an absolute path for a literal filename beginning with `>`.

A replacement applies the selected truncation again; replay alone leaves file bytes alone.
A later launch failure or interruption can leave output truncated. Special
files such as `/dev/null` retain the wrapper's ordinary open behavior.
See [runner §6](runner-design.md#6-adapters) for preparation failures,
permissions and interruption limits, and [deploy](deploy.md#read-the-engines-output)
for default log locations and output housekeeping.

Job scripts can call their engine through the CLI without a socket flag.
The engine supplies its own absolute `DSL41_SOCKET`, removes an inherited
value, and omits it when no socket exists. It cannot be overridden through
the job environment map. An explicit `-S`/`--socket` takes precedence;
without either a flag or `DSL41_SOCKET`, a socket command fails argument
validation. The absolute path must fit the host's Unix-socket path limit.
`DSL41_SOCKET` is unavailable in stream-path preflight: using it in any stream
path refuses startup, resume and update, even if inherited; reread reports
the error beside a diff (DL-459, DL-463).

### Write a command that takes signals

An operator sends signals to a running job with
`dsl41 sendevent -E SEND_SIGNAL -J job -k 10[,12,...]`. The engine stops nothing;
the signals reach the program, which decides what each one does. This works
only where the operator has turned on `engine.job_exec`
([deploy](deploy.md#what-the-main-config-selects)), and only for a command that
passes the five-line rule below. The engine then runs the command as
`exec COMMAND`, so the program, not the shell, is the job's process (DL-586).

1. Write one program and its arguments on one line, with spaces or tabs between words.
2. Start the program word with a literal `/`. It may be inside quotes, as in `/opt/'My App'/load.sh`.
3. Outside quotes, use ASCII letters, digits, `_ @ % + = : , . / -`, or `$NAME` and `${NAME}`.
4. Single quotes hold literal text. Double quotes hold text and the same variables, with no backtick, no other `$` and no backslash. Quotes must balance.
5. Any other command runs as written and refuses SEND_SIGNAL.

So `/opt/etl/load.sh EU "$RUN_DATE"` takes signals. `load.sh EU`, `$APP_HOME/bin/load.sh`,
`./load.sh`, `/opt/a.sh && /opt/b.sh`, `/opt/a.sh | tee x` and `/opt/a.sh > out` do not.
Put such a command in a script and name the script by its absolute path. For a script
under a variable directory, `/usr/bin/env "$APP_HOME/bin/load.sh" "$RUN_DATE"` passes on
GNU/Linux: the shell expands the variables, and `env` replaces itself with the script.

In JIL, a `command:` value that is wholly inside double quotes loses those quotes when it
is read: `command: "/opt/My App/load.sh"` runs `/opt/My` with the argument `App/load.sh`.
Quote the part that holds the space instead: `command: /opt/'My App'/load.sh EU`.

The refusal says which case applies: the setting was off when the attempt started, or
the command fails the rule. The engine decides at each launch. An update that turns the
setting on reaches the next launch, never the attempt that runs.

Know these limits before an operator turns the setting on:

- A signal sent while the job's profiles still run reaches the shell, not yet the program.
- Without `exec`, the shell may remain the job's process; it depends on the shell and on
  the profiles. Measured examples: EL8's `/bin/sh` (bash 4.4) replaces itself for a command
  alone and stays after a profile; Debian's dash stays after a profile; Debian's bash 5.2
  replaces itself after a plain profile and stays after one that sets a trap. Where the
  shell stayed, the setting changes what follows; elsewhere the program was already the
  job's process.
- A profile's EXIT, ERR, DEBUG and signal traps, and its `set -x` trace, do not apply to
  the program.
- A program killed by a signal ends TERMINATED. Where the shell stayed, it reported exit
  128+n instead, which the job's exit-code rules read, usually as FAILURE; so `n_retrys`
  and `f()` can see another result.
- With no trap involved, bash gives the program the environment variable `_` only without
  `exec`, and its `$BASH_COMMAND` reads `exec` with it. `SHLVL` can be one lower. bash
  before 4.4, outside the supported production baseline, gives 126 instead of 127 for a
  missing program.

## 7. Follow the other tracks for engine work

This page leaves installation and engine operation to the [operator guide](deploy.md),
compiler internals to the [architect track](architecture.md),
and each `--semantics` choice to the [switch contract](runner-design.md#8a-semantic-switches).
The authority for `stonebranch-semantics.md` and the UC backend is [DL-288](decision-log.md)
as ruled by DL-424.
