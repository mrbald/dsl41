# Simulation coverage register

For the architect, this register lists every behaviour the simulation side of dsl41 can
meet and says what the simulation does with it. Continue through
[the architect track](../README.md#documents). The compiler side fails closed:
lowering refuses unknown attributes that are not allow-listed (DL-07), and `minify`
refuses what it cannot classify. The simulation side runs on classified
choices and on pinned defaults. A pinned default that waits on an open
question is a `provisional` row. Rows are chosen by classification, not by
how often an estate meets the behaviour. If a construct can occur, it is
modelled, refused, or listed here as an explicit assumption.

The register covers estate-facing behaviour. The runner's
[control](control-protocol.md), [wrapper](wrapper-protocol.md) and
[statechart](statechart-engine.md) contracts define protocol vocabularies.

Each row has one of four classes.

- `supported`: the behaviour is modelled; the citation says how.
- `provisional`: a pinned default under an open question. The `label`
  column names the question. A row with no label says so in its effect and
  cites where the default is pinned. The `marker` column says `yes` when
  the code carries a `PENDING` marker for it. The `protocol` column names
  the runbook section that would settle it.
- `refused`: the behaviour is refused loudly; the citation is the refusing
  site.
- `passthrough`: the input is carried verbatim; the effect column names what
  is not implemented. Lint raises the warning `known-unsupported` when an input
  asks for that behaviour (DL-466). The effect column says when a row stays quiet.

A row id is `surface:member`. A sub-behaviour of a member adds `#facet`. The
`bound` column gives the limit of a bounded search, and the effect repeats
it.

Two readings are distinct. A static finding is exposure: the input may make
the behaviour apply. A runtime finding is an application: it did apply.
Rows here describe exposure. No collector records applications, so no run
output may claim a row was assessed.

The `detector` column says how far a row's scope is proven. Every row has a
trigger fixture, where the behaviour may apply, and a quiet fixture, where
it does not.

- `generic`: a reachable member row on a derived surface. The surface's one
  detector in the test finds the member in the trigger fixture and not in the quiet
  fixture.
- `none`: a facet row or a row on `runtime` or `adapter_policy`. The test
  checks only that the fixtures are well formed for their kind and reach
  the engine. A refused row's fixture must be refused.
- `unreachable`: no input reaches the member. The code can still emit it,
  as a defensive gate behind an earlier refusal.

Three limits hold for every row. A replay against recorded history proves
agreement on that history only. A probe result binds to the scheduler and
agent version, platform, configuration, and preconditions it ran under. A
bounded search proves absence within its bound only.

The rows are data in `src/dsl41/simulation_register_rows.py`. The table
below is generated from them by `scripts/render_simulation_coverage.py`.
`tests/test_simulation_register.py` fails when the two differ. Do not edit
the table by hand.

The same test derives the domain of every surface except `runtime` and
`adapter_policy` from the code's own inventories, such as attributes, statements,
condition grammar rules and terminals, calendar keywords, families,
operators, actions and forms, event kinds, statuses, timers, profile fields,
adapter and wrapper outcomes, event provenances, trace markers, preflight
codes, resource types, release policies, machine verdicts, and closed
Literal alternatives. A member of a derived surface
without a row fails the suite. So does a row whose member is gone.

Facet rows and the `runtime` and `adapter_policy` rows have no derived
domain. Review closes them. Two more checks narrow that space.

A row for a regex-bodied member carries the exact pattern. An edit to the
pattern fails the test until the row is revisited.

Every simulation `PENDING` marker site in `src/dsl41` is claimed by exactly
one row. The claiming row names the open question. The test excludes `U`-series
analysis markers, including `derive.py`'s `U1` OR-shape assumption; these are not simulation
defaults. The `Q8x` marker in the calendar module's docstring names the Q8 family and pins
nothing.

<!-- register:begin -->

### statement

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| statement:calendar | supported | SEM-36, DL-36 | - |  |  |  | generic | a standard calendar's date rows become the day set holcal and run_calendar read |
| statement:cycle | supported | SEM-39 | - |  |  |  | generic | a cycle's start_date/end_date pairs become the periods cycle-scoped tokens count in |
| statement:delete_blob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_blob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_box | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_box: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_connectionprofile | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_connectionprofile: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_glob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_glob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_global | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_global: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_job | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_job: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_job_type | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_job_type: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_machine | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_machine: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_monbro | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_monbro: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_resource | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_resource: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:delete_xinst | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses delete_xinst: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:ext_calendar | supported | SEM-36, DL-60 | - |  |  |  | generic | the Manage Calendars spelling of extended_calendar, accepted as input leniency |
| statement:extended_calendar | supported | SEM-36, DL-36 | - |  |  |  | generic | an extended calendar's rules compile to a day generator |
| statement:insert_blob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses insert_blob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:insert_connectionprofile | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses insert_connectionprofile: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:insert_glob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses insert_glob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:insert_global | supported | SEM-08 | - |  |  |  | generic | the declared value is the global's value on a run root's first start and at an update that adds the statement while the global has no row; a restart sets nothing (SEM-08) |
| statement:insert_job | supported | DL-29 | - |  |  |  | generic | a job definition is lowered whole: linkage, semantics, schedule and exec spec |
| statement:insert_job_type | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses insert_job_type: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:insert_machine | supported | DL-49 | - |  |  |  | generic | a machine definition is lowered to its type, node_name and pool members |
| statement:insert_monbro | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses insert_monbro: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:insert_resource | supported | DL-50 | - |  |  |  | generic | a resource definition sizes one capacity bucket |
| statement:insert_xinst | supported | SEM-07 | - |  |  |  | generic | an external-instance definition is carried; cross-instance atoms read it by name |
| statement:override_job | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses override_job: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:rename_job | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses rename_job: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_blob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_blob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_connectionprofile | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_connectionprofile: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_glob | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_glob: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_job | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_job: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_job_type | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_job_type: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_machine | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_machine: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_monbro | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_monbro: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_resource | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_resource: merging and out-of-scope object classes are semantics this compiler does not model |
| statement:update_xinst | refused | ir._Lowerer.run, DL-29 | - |  |  |  | generic | lowering refuses update_xinst: merging and out-of-scope object classes are semantics this compiler does not model |

### job_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| job_attr:FREE | supported | DL-50 | - |  |  |  | generic | overrides the resource's release default for this one request |
| job_attr:QUANTITY | supported | DL-21, DL-50 | - |  |  |  | generic | the units one resources group demands; a group without it is refused |
| job_attr:alarm_if_fail | supported | runner-design ss4, DL-469 | - |  |  |  | generic | resolved Boolean on job_failure; site hooks decide alerts |
| job_attr:alarm_if_terminated | supported | runner-design ss4, DL-469 | - |  |  |  | generic | explicit Boolean on job_terminated; site hooks decide alerts |
| job_attr:alarm_if_terminated#default | provisional | runner-design ss4, DL-469 | - |  |  |  | none | omission resolves true; the AutoSys default is unverified; no label was opened |
| job_attr:application | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | the application tag is carried; nothing schedules or reports by it; known-unsupported warns (DL-466) |
| job_attr:auto_delete | refused | runtime_policy.job_policy | - |  |  |  | generic | automatic deletion is refused because it would mutate the configured estate |
| job_attr:auto_hold | supported | dossier ss5 | - |  |  |  | generic | the member enters ON_HOLD when its box starts, instead of starting with it |
| job_attr:avg_runtime | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | the statistics seed is carried; no runtime estimate is computed from it; known-unsupported warns (DL-466) |
| job_attr:box_failure | supported | SEM-12 | - |  |  |  | generic | overrides a box's failure verdict, evaluated on every member transition while the box is RUNNING; DECLARING it suppresses the matching default fold, so an override that never becomes true leaves the box RUNNING (SEM-12) |
| job_attr:box_name | supported | SEM-11 | - |  |  |  | generic | names the box this job is a member of; the box's start starts the member |
| job_attr:box_success | supported | SEM-12 | - |  |  |  | generic | overrides a box's success verdict, evaluated on every member transition while the box is RUNNING, so an internal reference can finish the box early |
| job_attr:box_success#iced-member | provisional | SEM-12, SEM-20, DL-285, SEM-11 | Q6 |  | Q6 |  | none | an iced member is read as satisfied inside box_success, the same way it is read inside an ordinary condition; an ice on a member that has not run in its RUNNING box is itself a completion moment, so such a box_success fires on the ice (DL-285), and so does a box start that leaves no member in the run (SEM-11) |
| job_attr:box_terminator | supported | SEM-14 | - |  |  |  | generic | this member ending FAILURE terminates the whole box, and so does ending TERMINATED under box-terminator-on-terminated=true, the default |
| job_attr:chk_files | refused | runner_preflight._execution_input_preflight, DL-240 | - |  |  |  | generic | carried verbatim; never applied; real execution refuses it at preflight; rehearse and compile are unaffected; inert on a BOX (SEM-10) |
| job_attr:command | supported | runner-design ss6 | - |  |  |  | generic | the shell command the CMD adapter spawns, passed to /bin/sh verbatim |
| job_attr:condition | supported | SEM-02, SEM-08 | - |  |  |  | generic | the start gate: the job starts on the edge where its condition becomes true |
| job_attr:condition#queued-no-recheck | supported | DL-50, DL-257, oracle.Oracle._queued_recheck | - |  |  |  | none | Qr6 decided: the owner's default with a switch. A job admitted out of QUE_WAIT does not re-evaluate its condition, the vendor's EvaluateQueuedJobStarts=0; the vendor default is 1, which re-evaluates the starting conditions other than the day's date check (DL-250). queued-recheck selects 1 or 2 (DL-257) |
| job_attr:date_conditions | supported | SEM-30 | - |  |  |  | generic | the master switch: the time cluster is honoured only when it is truthy |
| job_attr:days_of_week | supported | SEM-30, SEM-31 | - |  |  |  | generic | the days a schedule tick may fall on, as two-letter tokens or `all` |
| job_attr:days_of_week#absent | provisional | SEM-30, job_timer | E10 | yes |  |  | none | a schedule with no days_of_week is read as every day |
| job_attr:description | passthrough | DL-466 | - |  |  |  | generic | descriptive metadata stays quiet on every record kind |
| job_attr:elevated | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | no privilege elevation happens; the child runs as the invoking user; known-unsupported warns (DL-466) |
| job_attr:envvars | refused | runner_preflight._execution_input_preflight, DL-240 | - |  |  |  | generic | carried verbatim; never applied; real execution refuses it at preflight; rehearse and compile are unaffected; inert on a BOX (SEM-10) |
| job_attr:exclude_calendar | supported | SEM-30, DL-56 | - |  |  |  | generic | the named calendar whose days are subtracted from the schedule's day set |
| job_attr:exclude_calendar#two-year-probe | supported | DL-56, DL-57, runner_preflight._calendar_preflight | - |  |  | 732 dates inclusive, anchor through anchor+731 days | none | preflight WARNs when the exclusion covers every eligible day it probes -- 732 dates inclusive, anchor through anchor+731 days; absence is proven within that bound only, and the run is warned, not refused |
| job_attr:fail_codes | supported | SEM-09, DL-33 | - |  |  |  | generic | the explicit failure set; present, it is the only verdict source (Q7, DL-58) |
| job_attr:group | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | the group tag is carried; nothing schedules or reports by group; known-unsupported warns (DL-466) |
| job_attr:heartbeat_interval | refused | runtime_policy.job_policy | - |  |  |  | generic | positive intervals refuse: no qualified heartbeat contract |
| job_attr:interactive | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | no interactive terminal is attached to the child process; known-unsupported warns (DL-466) |
| job_attr:job_class | refused | runtime_policy.job_policy | - |  |  |  | generic | job classes are refused because class capacity is unqualified |
| job_attr:job_load | supported | DL-50, DL-247 | - |  |  |  | generic | the machine-load units a start holds against the machine's max_load; only a positive priority checks them, while an unset or zero priority and a forced start skip the check and still hold the units |
| job_attr:job_load#absent | provisional | DL-50, ir.JobIR.job_load_units | Qr4 | yes |  |  | none | a job with no job_load demands zero machine-load units, so it never waits for load itself; with a positive priority it can still queue behind a higher-priority load waiter on its machine |
| job_attr:job_terminator | supported | SEM-14 | - |  |  |  | generic | this member is terminated when its box fails |
| job_attr:job_type | supported | SEM-10 | - |  |  |  | generic | selects the modelled job kind: CMD, BOX or FW |
| job_attr:machine | supported | DL-49, DL-52 | - |  |  |  | generic | names the machine the job runs on; the resolver refuses a foreign one; inert on a BOX (SEM-10) |
| job_attr:machine_method | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | per-member placement method is not implemented; DL-49 resolves placement; known-unsupported warns (DL-466) |
| job_attr:max_exit_success | supported | SEM-09, DL-33 | - |  |  |  | generic | shifts the SUCCESS/FAILURE boundary: exit codes up to it are a success |
| job_attr:max_run_alarm | supported | runner-design ss4, DL-469 | - |  |  |  | generic | positive minutes override the hook's global long-running threshold; zero keeps it |
| job_attr:min_run_alarm | passthrough | runtime_policy.job_policy | - |  |  |  | generic | validated and carried; known-unsupported warns for active values (DL-466) |
| job_attr:must_complete_times | supported | SEM-34 | - |  |  |  | generic | the RELATIVE form arms an alarm: a missed completion raises MUST_COMPLETE_ALARM and changes no status |
| job_attr:must_complete_times#absolute | supported | SEM-34, DL-253, oracle.Oracle._absolute_deadline | - |  |  | 00:00-71:59 | none | an ABSOLUTE must_complete_times, 00:00-71:59, arms MUST_COMPLETE_ALARM at the slot's must time on the tick's local day, hours 24-71 on the days after; 72:00 and above, a time below its own start time and a time not earlier than the next later start time of the same day are refused at lowering; the day's latest start time is not checked, its next run depending on the calendar |
| job_attr:must_complete_times#before-tick | provisional | SEM-34, DL-253, DL-260, oracle.Oracle._absolute_deadline | - |  |  |  | none | an absolute must time that resolves before its tick is due at the tick: both values reach it -- fold0 ticks a start in a spring change's missing hour past the gap, after the vendor's first minute of the next hour; vendor reaches it too on a change shape dst_change does not name, such as Europe/London's spring change; lowering refuses a must time below its own start time, so no other input reaches the pin, and no label was opened for it |
| job_attr:must_complete_times#dst | supported | SEM-34, DL-253, oracle_schedule._must_instant | - |  |  |  | none | an absolute must time in a spring change's missing hour is due in the first minute of the next hour (2:45 is 3:00:45), and at 3:00:59 when a start in the missing hour would run after it; in a fall change's repeated hour it takes the first pass, or the second when the start is in that hour too |
| job_attr:must_complete_times#start-mins | supported | SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset | - |  |  |  | none | a single relative offset counts against start_mins and broadcasts to every start_mins tick; the vendor refuses an absolute form there, a list of offsets there is not specified and stays open, and lowering refuses both |
| job_attr:must_complete_times#unmatched-slot | provisional | SEM-34, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset | - |  |  |  | none | an instant matching no start time uses the first offset, and an absolute form arms nothing there; no label was opened for the corner |
| job_attr:must_start_times | supported | SEM-34 | - |  |  |  | generic | the RELATIVE form arms an alarm: a missed start raises MUST_START_ALARM and changes no status |
| job_attr:must_start_times#absolute | supported | SEM-34, DL-253, oracle.Oracle._absolute_deadline | - |  |  | 00:00-71:59 | none | an ABSOLUTE must_start_times, 00:00-71:59, arms MUST_START_ALARM at the slot's must time on the tick's local day, hours 24-71 on the days after; 72:00 and above, a time below its own start time and a time not earlier than the next later start time of the same day are refused at lowering; the day's latest start time is not checked, its next run depending on the calendar |
| job_attr:must_start_times#before-tick | provisional | SEM-34, DL-253, DL-260, oracle.Oracle._absolute_deadline | - |  |  |  | none | an absolute must time that resolves before its tick is due at the tick: both values reach it -- fold0 ticks a start in a spring change's missing hour past the gap, after the vendor's first minute of the next hour; vendor reaches it too on a change shape dst_change does not name, such as Europe/London's spring change; lowering refuses a must time below its own start time, so no other input reaches the pin, and no label was opened for it |
| job_attr:must_start_times#dst | supported | SEM-34, DL-253, oracle_schedule._must_instant | - |  |  |  | none | an absolute must time in a spring change's missing hour is due in the first minute of the next hour (2:05 is 3:00:05); in a fall change's repeated hour it takes the first pass, or the second when the start is in that hour too; other change shapes keep the fold=0 conversion |
| job_attr:must_start_times#start-mins | supported | SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset | - |  |  |  | none | a single relative offset counts against start_mins and broadcasts to every start_mins tick; the vendor refuses an absolute form there, a list of offsets there is not specified and stays open, and lowering refuses both |
| job_attr:must_start_times#unmatched-slot | provisional | SEM-34, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset | - |  |  |  | none | an instant matching no start time uses the first offset, and an absolute form arms nothing there; no label was opened for the corner |
| job_attr:n_retrys | passthrough | DL-485 | - |  |  |  | generic | live CMD jobs retry failing exits inside their live run; play and rehearse do not retry; CMD counts do not warn |
| job_attr:n_retrys#box | passthrough | DL-469 | - |  |  |  | none | counts 1..20 warn without retrying; zero stays quiet |
| job_attr:n_retrys#fw | passthrough | DL-469 | - |  |  |  | none | counts 1..20 warn without retrying; zero stays quiet |
| job_attr:notification_alarm_types | refused | runtime_policy.job_policy | - |  |  |  | generic | nonempty alarm filters refuse: grammar is unqualified |
| job_attr:notification_emailaddress | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_emailaddress_on_alarm | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_emailaddress_on_failure | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_emailaddress_on_success | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_emailaddress_on_terminated | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_msg | passthrough | dossier ss5, DL-32 | - |  |  |  | generic | notification text is carried; known-unsupported warns when nonempty (DL-466) |
| job_attr:notification_template | refused | runtime_policy.job_policy | - |  |  |  | generic | nonempty templates refuse: lookup grammar is unqualified |
| job_attr:owner | refused | runner_preflight._owner_preflight | - |  |  |  | generic | an owner other than the invoking user is refused at preflight: there is no setuid; inert on a BOX (SEM-10) |
| job_attr:permission | refused | runtime_policy.job_policy | - |  |  |  | generic | per-job permissions are refused; engine access policy applies |
| job_attr:priority | supported | DL-50, DL-247, DL-255 | - |  |  |  | generic | orders the QUE_WAIT queue, lower number first; a positive priority makes a start check machine load, a job waiting for load blocks every lower positive priority on its machine, and a job past its load check that waits on a named resource blocks every lower positive priority naming any resource it names |
| job_attr:priority#unset-order | provisional | DL-50, DL-247, capacity.CapacityPool.sorted_waiters | Qr2 | yes |  |  | none | a resource waiter with no priority is assumed to sort behind every declared priority, explicit 0 included, though the vendor default is 0 |
| job_attr:profile | supported | runner_adapters._build_run_spec, DL-492 | - |  |  |  | generic | sourced after the site profile and before the command; failure exits the script; inert on a BOX (SEM-10) |
| job_attr:profile#sourcing-failure | provisional | runner_adapters._build_run_spec | E5 | yes |  |  | none | a failing site or job profile exits the whole script with its status (DL-492); vendor parity pending |
| job_attr:resources | supported | DL-21, DL-50, DL-255 | - |  |  |  | generic | the resource groups a start must satisfy before it may run; a job with a positive priority that waits on any of them blocks every lower positive priority naming any of them, a forced start included, and holds no load while it waits |
| job_attr:resources#duplicate | refused | runner_preflight._resource_preflight, DL-50 | - |  |  |  | none | a job naming one resource twice is refused at preflight as ambiguous demand; a direct oracle caller instead SUMS the quantities and takes the most restrictive release policy |
| job_attr:run_calendar | supported | SEM-30, DL-56 | - |  |  |  | generic | the named calendar whose days are the schedule's day set |
| job_attr:run_window | supported | SEM-33 | - |  |  |  | generic | a gate, not a trigger: a start outside the window defers or drops, never fires early; a box start decides it for a waiting member (DL-246) |
| job_attr:run_window#box-start-defer | provisional | SEM-33, DL-246, oracle.Oracle._window_pass | - |  |  |  | none | the STARTJOB a box start defers to the next window opening is a start attempt with a schedule tick's standing, through the normal gates; how it composes with the member's own start_times is undocumented, at most one start per box run still holds, and no label was opened for it |
| job_attr:run_window#dst-both-in-hour | provisional | SEM-33, DL-249, oracle_schedule._window_span | - |  |  |  | none | when both endpoints fall in the hour a DST change touches, two readings are pinned: in fall the close follows the opening into the second, standard-time pass, and in spring the vendor's 'first minute after 3:00' opening is exactly 03:00; the vendor text does not settle either, and no label was opened for it |
| job_attr:run_window#dst-change | supported | SEM-33, DL-249, oracle_schedule._window_span | - |  |  |  | none | near a one-hour DST change at 02:00 local the window's endpoints follow the vendor's rules: in spring an opening in the missing hour moves to 03:00 and a close in it keeps the window's length; in fall an opening in the repeated hour takes the standard-time pass and a close takes the daylight-time pass unless the opening is in that hour too |
| job_attr:run_window#dst-other-shape | provisional | SEM-33, DL-249, oracle.Oracle._window_side | - |  |  |  | none | a DST change of another shape (a half-hour change, a change at another hour) keeps the wall-time comparison: the vendor's endpoint rules are unverified there, and no label was opened for it |
| job_attr:run_window#equal-endpoints | provisional | SEM-33, oracle.Oracle._window_side | - |  |  |  | none | a window whose endpoints are equal ADMITS that one instant -- `lo <= now <= hi` is inclusive at both ends, so the window is not empty and not all day; the pin is undocumented and no label was opened for it |
| job_attr:run_window#midpoint-tie | provisional | SEM-33, oracle.Oracle._window_side | - |  |  |  | none | a start exactly halfway between the previous close and the next opening DEFERS to the opening rather than dropping; the tie is undocumented and no label was opened for it |
| job_attr:send_notification | passthrough | runtime_policy.job_policy | - |  |  |  | generic | validated and carried; known-unsupported warns for active values (DL-466) |
| job_attr:shell | refused | runtime_policy.job_policy | - |  |  |  | generic | explicit JIL shell refuses; engine.job_shell is the configuration interface |
| job_attr:start_mins | supported | SEM-32 | - |  |  |  | generic | the minutes past each hour a schedule tick fires at on an eligible day |
| job_attr:start_times | supported | SEM-32 | - |  |  |  | generic | the wall-clock times a schedule tick fires at on an eligible day |
| job_attr:status | supported | SEM-24, DL-561 | - |  |  |  | generic | the definition-time status: the vendor's seven values; an out-of-band state seeds a flag, a run state seeds the status with no run |
| job_attr:std_err_file | supported | runner_environment.resolve_streams, DL-447 | - |  |  |  | generic | explicit stderr uses the configured default mode (DL-492); > truncates before each launch, >> appends (DL-460); inert on a BOX (SEM-10); $VAR and ${VAR} resolve once before profile execution |
| job_attr:std_in_file | supported | runner_adapters._build_run_spec | - |  |  |  | generic | the child reads stdin from here instead of /dev/null; inert on a BOX (SEM-10); $VAR and ${VAR} resolve once before profile execution (DL-447) |
| job_attr:std_out_file | supported | runner_environment.resolve_streams, DL-447 | - |  |  |  | generic | explicit stdout uses the configured default mode (DL-492); > truncates before each launch, >> appends (DL-460); inert on a BOX (SEM-10); $VAR and ${VAR} resolve once before profile execution |
| job_attr:success_codes | supported | SEM-09, DL-33 | - |  |  |  | generic | the explicit success set; with no fail_codes beside it, it alone decides the verdict |
| job_attr:term_run_time | supported | dossier ss5, oracle.Oracle._arm_term_run_time | - |  |  |  | generic | new source accepts 0..527040 minutes (DL-469); arms a timer that TERMINATEs the run after n minutes; zero means no limit and arms no timer (DL-241) |
| job_attr:timezone | supported | SEM-35 | - |  |  |  | generic | the zone every schedule time on this job is read in |
| job_attr:timezone#dst-fold | supported | SEM-32, SEM-35, DL-260, timezones.start_time_instants | - |  |  |  | none | on a one-hour DST change at 02:00 local, start_times in the repeated hour fire once, in the second pass, and start_mins fire in both passes; a start time in the missing hour fires in the first minute of 03:00 with its minute as seconds (2:05 at 3:00:05), only the first such start time fires, and start_mins ticks in the missing hour do not exist. The dst-start-times=fold0 switch selects the fold=0 conversion instead |
| job_attr:timezone#dst-other-shape | provisional | SEM-32, DL-260, timezones.start_time_instants | - |  |  |  | none | a DST change of another shape (a half-hour change, a change at another hour) keeps the fold=0 conversion of start_times and start_mins: the vendor's rules are unverified there, and no label was opened for it |
| job_attr:ulimit | supported | runtime_policy.job_limits, DL-492 | - |  |  |  | generic | CMD child resource limits apply before the shell starts; profiles can lower them |
| job_attr:watch_file | supported | runner-design ss6, ss8a, DL-258 | - |  |  |  | generic | the exact path or final-component * or ? pattern an FW job polls; any one qualifying match can complete it under runner-design ss6: exact paths without sampled history use size-only stability, wildcards and sampled runs use five-field samples per pathname and file identity (DL-461, DL-467) |
| job_attr:watch_file#stat-error | provisional | runner-design ss6, runner_adapters.FileWatcherAdapter | - |  |  |  | none | EVERY stat error reads as the file being absent -- a permission denial is not told apart from a missing file -- and the watch resets its stable count and keeps polling; no label was opened for it |
| job_attr:watch_file_min_size | supported | runner-design ss6 | - |  |  |  | generic | the minimum size any one matching file must reach before the FW job completes |
| job_attr:watch_file_min_size#steady-size | provisional | runner_adapters.FileWatcherAdapter | E6 | yes |  |  | none | two qualifying polls must agree on size for an exact path without sampled history, or on device, inode, size, mtime_ns and ctime_ns per pathname for wildcards and sampled runs; replacement or disappearance resets that pathname's count (DL-461, DL-467) |
| job_attr:watch_interval | supported | runner-design ss6 | - |  |  |  | generic | the poll interval of an FW job, in seconds |
| job_attr:watch_interval#default | provisional | runner_adapters.FileWatcherAdapter | E6 | yes |  |  | none | an FW job with no watch_interval uses engine.fw_default_interval_s, default 60; an in-flight watch retains its interval until restart (DL-469) |

### machine_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| machine_attr:* | passthrough | ir._Lowerer._lower_machine, DL-28 | - |  |  |  | generic | other machine attributes are carried; known-unsupported warns unless empty or description (DL-466) |
| machine_attr:factor | passthrough | DL-49 | - |  |  |  | generic | the per-member load factor is carried; known-unsupported warns (DL-466) |
| machine_attr:machine | supported | DL-49 | - |  |  |  | generic | opens one pool member inside a virtual machine |
| machine_attr:max_load | supported | DL-50 | - |  |  |  | generic | sizes the machine's load bucket; an absent one is AutoSys's unlimited default |
| machine_attr:max_load#pool | provisional | DL-49, DL-466, lint.rule_known_unsupported | Qr3 | yes |  |  | none | a pool machine carries no load throttle; known-unsupported names max_load (DL-466) |
| machine_attr:node_name | supported | DL-49, DL-52 | - |  |  |  | generic | the host an agent or real machine resolves to |
| machine_attr:type | supported | DL-49 | - |  |  |  | generic | selects the resolver's machine kind: a, r, n or v |

### resource_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| resource_attr:* | passthrough | ir._Lowerer._lower_resource, DL-28 | - |  |  |  | generic | other resource attributes are carried; known-unsupported warns unless empty or description (DL-466) |
| resource_attr:amount | supported | DL-50 | - |  |  |  | generic | sizes the resource's semaphore bucket |
| resource_attr:amount#absent | refused | runner_preflight._resource_preflight, DL-50 | - |  |  |  | none | an unsized resource a job requires refuses the run; the semaphore cannot be sized |
| resource_attr:res_type | supported | DL-50 | - |  |  |  | generic | sets the resource's default release: R renewable, D depletable, T threshold |
| resource_attr:res_type#absent | supported | DL-50, capacity.resource_type | - |  |  |  | none | a resource with no res_type reads as renewable |
| resource_attr:res_type#unknown | refused | runner_preflight._resource_preflight, DL-50 | - |  |  |  | none | a res_type outside R/D/T has unknown release semantics and refuses the run |

### xinst_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| xinst_attr:* | passthrough | ir._Lowerer._lower_xinst, DL-28 | - |  |  |  | generic | other external-instance attributes are carried; known-unsupported warns unless empty or description (DL-466) |
| xinst_attr:xtype | supported | SEM-07, DL-28 | - |  |  |  | generic | the external instance's type; a definition without it is refused |

### global_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| global_attr:value | supported | SEM-08 | - |  |  |  | generic | the global's declared value, unquoted, as value() comparands read it |

### calendar_attr

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calendar_attr:adjust | supported | SEM-36, SEM-38 | - |  |  |  | generic | a uniform blind day shift applied to every surviving day; the documented range is -9..+9 and anything outside it refuses the calendar |
| calendar_attr:adjust#absent | supported | SEM-36, autocal.compile_calendar | - |  |  |  | none | an absent or blank adjust is zero: no day is shifted |
| calendar_attr:adjust#with-replacement | provisional | SEM-38, DL-59 | Q8b | yes | Q8b |  | none | disposition replaces first, then the blind adjust shifts every survivor |
| calendar_attr:condition | supported | SEM-37, DL-57 | - |  |  |  | generic | one date-condition rule; the rules of a calendar union into its day set |
| calendar_attr:cyccal | supported | SEM-36, SEM-39 | - |  |  |  | generic | names the cycle whose periods the cycle-scoped tokens count in |
| calendar_attr:description | passthrough | SEM-36 | - |  |  |  | generic | descriptive metadata stays quiet on every record kind (DL-466) |
| calendar_attr:end_date | supported | SEM-39 | - |  |  |  | generic | closes the cycle period its preceding start_date opened |
| calendar_attr:holcal | supported | SEM-36 | - |  |  |  | generic | names the standard calendar whose days are this calendar's holidays |
| calendar_attr:holiday | supported | SEM-36, SEM-38 | - |  |  |  | generic | what happens to a generated day that is a holiday; it governs holcal dates outright |
| calendar_attr:holiday#absent | supported | SEM-38, DL-58, DL-244, autocal.CompiledCalendar._dispose | - |  |  |  | none | with no holiday action a holcal date gets no treatment of its own: it falls through to the non_workday branch, which treats it as a non-workday regardless of its own weekday, so a holiday ON a workday is governed by the non_workday action exactly like a weekend non-workday would be |
| calendar_attr:non_workday | supported | SEM-36, SEM-38 | - |  |  |  | generic | what happens to a generated day that is not a workday: filter or replacement |
| calendar_attr:non_workday#absent | supported | SEM-38, autocal.CompiledCalendar._dispose | - |  |  |  | none | with no non_workday action a generated day is kept exactly as it falls |
| calendar_attr:start_date | supported | SEM-39 | - |  |  |  | generic | opens one cycle period; it pairs positionally with the end_date after it |
| calendar_attr:workday | supported | SEM-36 | - |  |  |  | generic | the weekday mask every workday-scoped token and W/P walk counts in |
| calendar_attr:workday#absent | supported | SEM-36, autocal.compile_calendar | - |  |  |  | none | an absent or blank workday is Monday to Friday |
| calendar_attr:workday#all | supported | SEM-36, DL-60 | - |  |  |  | none | the observed `all` serialization makes every day a workday |
| calendar_attr:workday#codes | supported | SEM-36 | - |  |  |  | none | the comma list of day codes is the third accepted serialization |
| calendar_attr:workday#mask | supported | SEM-36 | - |  |  |  | none | the positional seven-character mask reads Monday first |

### job_type

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| job_type:b | supported | SEM-10 | - |  |  |  | generic | the b spelling selects its modelled job kind |
| job_type:box | supported | SEM-10 | - |  |  |  | generic | the box spelling selects its modelled job kind |
| job_type:c | supported | SEM-10 | - |  |  |  | generic | the c spelling selects its modelled job kind |
| job_type:cmd | supported | SEM-10 | - |  |  |  | generic | the cmd spelling selects its modelled job kind |
| job_type:f | supported | SEM-10 | - |  |  |  | generic | the f spelling selects its modelled job kind |
| job_type:fw | supported | SEM-10 | - |  |  |  | generic | the fw spelling selects its modelled job kind |

### bool_spelling

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| bool_spelling:0 | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | 0 is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:1 | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | 1 is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:false | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | false is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:n | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | n is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:no | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | no is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:true | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | true is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:y | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | y is accepted as a boolean attribute value, case-insensitively |
| bool_spelling:yes | supported | ir._Lowerer._bool_attr | - |  |  |  | generic | yes is accepted as a boolean attribute value, case-insensitively |

### day_token

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| day_token:all | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | all is accepted in days_of_week and folds to its two-letter token |
| day_token:fr | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | fr is accepted in days_of_week and folds to its two-letter token |
| day_token:friday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | friday is accepted in days_of_week and folds to its two-letter token |
| day_token:mo | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | mo is accepted in days_of_week and folds to its two-letter token |
| day_token:monday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | monday is accepted in days_of_week and folds to its two-letter token |
| day_token:sa | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | sa is accepted in days_of_week and folds to its two-letter token |
| day_token:saturday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | saturday is accepted in days_of_week and folds to its two-letter token |
| day_token:su | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | su is accepted in days_of_week and folds to its two-letter token |
| day_token:sunday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | sunday is accepted in days_of_week and folds to its two-letter token |
| day_token:th | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | th is accepted in days_of_week and folds to its two-letter token |
| day_token:thursday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | thursday is accepted in days_of_week and folds to its two-letter token |
| day_token:tu | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | tu is accepted in days_of_week and folds to its two-letter token |
| day_token:tuesday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | tuesday is accepted in days_of_week and folds to its two-letter token |
| day_token:we | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | we is accepted in days_of_week and folds to its two-letter token |
| day_token:wednesday | supported | SEM-30, ir._Lowerer._days_of_week | - |  |  |  | generic | wednesday is accepted in days_of_week and folds to its two-letter token |

### initial_status

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| initial_status:FAILURE | supported | SEM-24, DL-561 | - |  |  |  | generic | FAILURE at definition time makes the row in that status with no run and no times; the seed wakes nothing |
| initial_status:INACTIVE | supported | SEM-24 | - |  |  |  | generic | INACTIVE at definition time is modelled: an INACTIVE row, flagged for an out-of-band value |
| initial_status:ON_HOLD | supported | SEM-24 | - |  |  |  | generic | ON_HOLD at definition time is modelled: an INACTIVE row, flagged for an out-of-band value |
| initial_status:ON_ICE | supported | SEM-24 | - |  |  |  | generic | ON_ICE at definition time is modelled: an INACTIVE row, flagged for an out-of-band value |
| initial_status:ON_NOEXEC | supported | SEM-24 | - |  |  |  | generic | ON_NOEXEC at definition time is modelled: an INACTIVE row, flagged for an out-of-band value |
| initial_status:SUCCESS | supported | SEM-24, DL-561 | - |  |  |  | generic | SUCCESS at definition time makes the row in that status with no run and no times; the seed wakes nothing |
| initial_status:TERMINATED | supported | SEM-24, DL-561 | - |  |  |  | generic | TERMINATED at definition time makes the row in that status with no run and no times; the seed wakes nothing |

### machine_type

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| machine_type:a | supported | DL-49 | - |  |  |  | generic | machine type a resolves to a host the DL-52 identity rules compare |
| machine_type:n | supported | DL-49 | - |  |  |  | generic | machine type n resolves to a host the DL-52 identity rules compare |
| machine_type:r | supported | DL-49 | - |  |  |  | generic | machine type r resolves to a host the DL-52 identity rules compare |
| machine_type:v | supported | DL-49 | - |  |  |  | generic | machine type v resolves to a host the DL-52 identity rules compare |
| machine_type:v#load-throttle | provisional | DL-49, ir.MachineIR.max_load_units | Qr3 | yes |  |  | none | a virtual machine carries no machine-load throttle of its own |

### res_type

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| res_type:D | supported | DL-50 | - |  |  |  | generic | res_type D sets the bucket's default release behaviour |
| res_type:R | supported | DL-50 | - |  |  |  | generic | res_type R sets the bucket's default release behaviour |
| res_type:T | supported | DL-50 | - |  |  |  | generic | res_type T sets the bucket's default release behaviour |

### free_code

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| free_code:A | supported | DL-50 | - |  |  |  | generic | FREE=A overrides the resource's release default for one request |
| free_code:A#depletable | refused | runner_preflight._resource_preflight, DL-287 | - |  |  |  | none | FREE=A on a depletable is refused at preflight: the vendor documents FREE for renewables only, and its effect there is open (Q12). FREE=N on a depletable runs; an oracle-direct caller is not refused |
| free_code:N | supported | DL-50 | - |  |  |  | generic | FREE=N overrides the resource's release default for one request |
| free_code:Y | supported | DL-50 | - |  |  |  | generic | FREE=Y overrides the resource's release default for one request |
| free_code:Y#depletable | refused | runner_preflight._resource_preflight, DL-287 | - |  |  |  | none | FREE=Y on a depletable is refused at preflight: the vendor documents FREE for renewables only, and its effect there is open (Q12). FREE=N on a depletable runs; an oracle-direct caller is not refused |

### release_policy

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| release_policy:completion | supported | DL-50, capacity.release_policy | - |  |  |  | generic | units are released on completion |
| release_policy:never | supported | DL-50, capacity.release_policy | - |  |  |  | generic | units are released on never |
| release_policy:success | supported | DL-50, capacity.release_policy | - |  |  |  | generic | units are released on success |
| release_policy:success#free-absent | supported | DL-50, DL-256, capacity.release_policy | - |  |  |  | none | Qr1 decided: the vendor default with a switch. A renewable request with no FREE frees on SUCCESS only, the documented default Y, and holds its units after FAILURE or TERMINATED until RELEASE_RESOURCE or the job's next run; renewable-free=A selects free on every completion (DL-256) |

### cond_rule

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cond_rule:atom | supported | SEM-02, SEM-03 | - |  |  |  | generic | one of the three atom kinds |
| cond_rule:atom_or_group | supported | SEM-02, SEM-03 | - |  |  |  | generic | an atom or a parenthesised expression |
| cond_rule:binop | supported | SEM-02, SEM-03 | - |  |  |  | generic | two operands joined by one operator |
| cond_rule:exitcode_atom | supported | SEM-02, SEM-03 | - |  |  |  | generic | an exit-code comparison against a job's last run |
| cond_rule:expr | supported | SEM-02, SEM-03 | - |  |  |  | generic | an expression, flat left-to-right over & and \| |
| cond_rule:global_atom | supported | SEM-02, SEM-03 | - |  |  |  | generic | a global-variable comparison |
| cond_rule:global_name | supported | SEM-02, SEM-03 | - |  |  |  | generic | the global variable's name |
| cond_rule:global_value | supported | SEM-02, SEM-03 | - |  |  |  | generic | the comparand, quoted or bare |
| cond_rule:job_ref | supported | SEM-02, SEM-03 | - |  |  |  | generic | a job name, with an optional cross-instance suffix |
| cond_rule:job_ref#cross-instance | supported | SEM-07, oracle.Oracle._atom_true | - |  |  |  | none | a job^INST atom reads an instance-qualified pseudo-job that only an injected STATUS can set |
| cond_rule:lookback | supported | SEM-02, SEM-03 | - |  |  |  | generic | the SEM-04 lookback qualifier on an atom |
| cond_rule:op | supported | SEM-02, SEM-03 | - |  |  |  | generic | the operator between two operands |
| cond_rule:paren | supported | SEM-02, SEM-03 | - |  |  |  | generic | an explicitly grouped subexpression |
| cond_rule:start | supported | SEM-02, SEM-03 | - |  |  |  | generic | the whole condition expression is one parse |
| cond_rule:status_atom | supported | SEM-02, SEM-03 | - |  |  |  | generic | a job-status test, optionally qualified by a lookback |

### cond_terminal

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cond_terminal:AND=& | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes AND=& and the transformer gives it its SEM meaning |
| cond_terminal:AND=and | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes AND=and and the transformer gives it its SEM meaning |
| cond_terminal:BARE_VALUE | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | an unquoted comparand: anything but whitespace, parentheses and the operators |
| cond_terminal:CIRCUMFLEX | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | introduces the cross-instance suffix of a job reference (SEM-07) |
| cond_terminal:CMP_OP=!= | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP=!= and the transformer gives it its SEM meaning |
| cond_terminal:CMP_OP=< | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP=< and the transformer gives it its SEM meaning |
| cond_terminal:CMP_OP=<= | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP=<= and the transformer gives it its SEM meaning |
| cond_terminal:CMP_OP== | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP== and the transformer gives it its SEM meaning |
| cond_terminal:CMP_OP=> | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP=> and the transformer gives it its SEM meaning |
| cond_terminal:CMP_OP=>= | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes CMP_OP=>= and the transformer gives it its SEM meaning |
| cond_terminal:COMMA | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | separates a job reference from its lookback qualifier (SEM-04) |
| cond_terminal:EXITCODE_KW=e | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes EXITCODE_KW=e and the transformer gives it its SEM meaning |
| cond_terminal:EXITCODE_KW=exitcode | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes EXITCODE_KW=exitcode and the transformer gives it its SEM meaning |
| cond_terminal:GLOBAL_NAME | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | a global variable name: anything but whitespace, parentheses, comma, the comparison characters and the operators |
| cond_terminal:INSTANCE_NAME | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | a cross-instance suffix: letters, digits, underscore, hash, at or dollar |
| cond_terminal:INT | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the integer an exitcode_atom compares against, ASCII digits only |
| cond_terminal:JOB_NAME | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | a job name: any run of characters except whitespace, parentheses, comma, caret, the operators and a bare colon; a colon inside a name is escaped |
| cond_terminal:LOOKBACK_TOKEN | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | three lookback spellings: bare hours, `hhhh.mm` and `hhhh\:mm`, with one to four hour digits and one or two minute digits; the mm RANGE is checked at lowering, not here |
| cond_terminal:LPAR | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | opens an atom's argument list and a parenthesised group |
| cond_terminal:OR=or | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes OR=or and the transformer gives it its SEM meaning |
| cond_terminal:OR=\| | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes OR=\| and the transformer gives it its SEM meaning |
| cond_terminal:QUOTED | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | a double-quoted comparand with no interior quote; the quotes are stripped from the semantic value |
| cond_terminal:RPAR | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | closes an atom's argument list and a parenthesised group |
| cond_terminal:STATUS_KW=d | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=d and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=done | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=done and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=f | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=f and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=failure | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=failure and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=n | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=n and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=notrunning | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=notrunning and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=s | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=s and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=success | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=success and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=t | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=t and the transformer gives it its SEM meaning |
| cond_terminal:STATUS_KW=terminated | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes STATUS_KW=terminated and the transformer gives it its SEM meaning |
| cond_terminal:VALUE_KW=v | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes VALUE_KW=v and the transformer gives it its SEM meaning |
| cond_terminal:VALUE_KW=value | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | the grammar lexes VALUE_KW=value and the transformer gives it its SEM meaning |
| cond_terminal:WS | supported | SEM-02, SEM-03, SEM-04 | - |  |  |  | generic | whitespace between tokens -- space, tab, form feed, carriage return or newline -- lexed and then discarded, so it is never a token |

### lookback_kind

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| lookback_kind:indefinite | supported | SEM-04 | - |  |  |  | generic | the indefinite lookback shape is modelled by the oracle's atom evaluation |
| lookback_kind:window | supported | SEM-04 | - |  |  |  | generic | the window lookback shape is modelled by the oracle's atom evaluation |
| lookback_kind:zero | supported | SEM-04 | - |  |  |  | generic | the zero lookback shape is modelled by the oracle's atom evaluation |

### atom_status

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| atom_status:DONE | supported | SEM-02, SEM-05 | - |  |  |  | generic | a DONE atom reads the referenced job's current recorded status |
| atom_status:FAILURE | supported | SEM-02, SEM-05 | - |  |  |  | generic | a FAILURE atom reads the referenced job's current recorded status |
| atom_status:NOTRUNNING | supported | SEM-02, SEM-05 | - |  |  |  | generic | a NOTRUNNING atom reads the referenced job's current recorded status |
| atom_status:SUCCESS | supported | SEM-02, SEM-05 | - |  |  |  | generic | a SUCCESS atom reads the referenced job's current recorded status |
| atom_status:TERMINATED | supported | SEM-02, SEM-05 | - |  |  |  | generic | a TERMINATED atom reads the referenced job's current recorded status |

### cal_keyword

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_keyword:apr | supported | SEM-37 | - |  |  |  | generic | the apr keyword generates its documented day set |
| cal_keyword:aug | supported | SEM-37 | - |  |  |  | generic | the aug keyword generates its documented day set |
| cal_keyword:cycle | supported | SEM-37 | - |  |  |  | generic | the cycle keyword generates its documented day set |
| cal_keyword:daily | supported | SEM-37 | - |  |  |  | generic | the daily keyword generates its documented day set |
| cal_keyword:dec | supported | SEM-37 | - |  |  |  | generic | the dec keyword generates its documented day set |
| cal_keyword:eom | supported | SEM-37 | - |  |  |  | generic | the eom keyword generates its documented day set |
| cal_keyword:eomweek | supported | SEM-37 | - |  |  |  | generic | the eomweek keyword generates its documented day set |
| cal_keyword:eomwork | supported | SEM-37 | - |  |  |  | generic | the eomwork keyword generates its documented day set |
| cal_keyword:feb | supported | SEM-37 | - |  |  |  | generic | the feb keyword generates its documented day set |
| cal_keyword:fom | supported | SEM-37 | - |  |  |  | generic | the fom keyword generates its documented day set |
| cal_keyword:fomweek | supported | SEM-37 | - |  |  |  | generic | the fomweek keyword generates its documented day set |
| cal_keyword:fomwork | supported | SEM-37 | - |  |  |  | generic | the fomwork keyword generates its documented day set |
| cal_keyword:fri | supported | SEM-37 | - |  |  |  | generic | the fri keyword generates its documented day set |
| cal_keyword:jan | supported | SEM-37 | - |  |  |  | generic | the jan keyword generates its documented day set |
| cal_keyword:jul | supported | SEM-37 | - |  |  |  | generic | the jul keyword generates its documented day set |
| cal_keyword:jun | supported | SEM-37 | - |  |  |  | generic | the jun keyword generates its documented day set |
| cal_keyword:mar | supported | SEM-37 | - |  |  |  | generic | the mar keyword generates its documented day set |
| cal_keyword:may | supported | SEM-37 | - |  |  |  | generic | the may keyword generates its documented day set |
| cal_keyword:mon | supported | SEM-37 | - |  |  |  | generic | the mon keyword generates its documented day set |
| cal_keyword:nov | supported | SEM-37 | - |  |  |  | generic | the nov keyword generates its documented day set |
| cal_keyword:oct | supported | SEM-37 | - |  |  |  | generic | the oct keyword generates its documented day set |
| cal_keyword:sat | supported | SEM-37 | - |  |  |  | generic | the sat keyword generates its documented day set |
| cal_keyword:sep | supported | SEM-37 | - |  |  |  | generic | the sep keyword generates its documented day set |
| cal_keyword:sun | supported | SEM-37 | - |  |  |  | generic | the sun keyword generates its documented day set |
| cal_keyword:thu | supported | SEM-37 | - |  |  |  | generic | the thu keyword generates its documented day set |
| cal_keyword:tue | supported | SEM-37 | - |  |  |  | generic | the tue keyword generates its documented day set |
| cal_keyword:wed | supported | SEM-37 | - |  |  |  | generic | the wed keyword generates its documented day set |
| cal_keyword:weekdays | supported | SEM-37 | - |  |  |  | generic | the weekdays keyword generates its documented day set |
| cal_keyword:workdays | supported | SEM-37 | - |  |  |  | generic | the workdays keyword generates its documented day set |

### cal_family

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_family:cddd | supported | SEM-37 | - |  |  |  | generic | the nth named weekday of a cycle period, `#`/`M`, 1..53 or `L` |
| cal_family:cweek | supported | SEM-37 | - |  |  |  | generic | the nth seven-day chunk of a cycle period, `#`/`M`/`X`, 1..53; `L` belongs to the parity form |
| cal_family:cweek_parity | supported | SEM-37 | - |  |  |  | generic | every even (`E`) or odd (`O`) chunk of a period, or its last (`L`) |
| cal_family:cwek | refused | autocal._parse_token, SEM-37 | - |  |  |  | generic | a cycle-week ordinal, `#`/`M`/`X` with one digit or `L`, whose definitions are garbled in the vendor's own render; refused rather than guessed, because no sane default exists |
| cal_family:cwrk | supported | SEM-37 | - |  |  |  | generic | the nth workday of a cycle period, `#`/`M`/`X`, 1..365 or `L` |
| cal_family:cycl | supported | SEM-37 | - |  |  |  | generic | the nth day of a cycle period, `#`/`M`/`X`, 1..365 or `L` |
| cal_family:cycp | supported | SEM-37 | - |  |  |  | generic | the nth cycle period itself, 1..30; no from-end or excluded form |
| cal_family:day_ordinal | supported | SEM-37 | - |  |  |  | generic | the nth named weekday of the month, `#`/`M`, a SINGLE digit 1..5 or `L` |
| cal_family:mnthd | supported | SEM-37 | - |  |  |  | generic | the nth day of the month, `#`/`M`/`X`, 1..31 or `L` |
| cal_family:month_ordinal | supported | SEM-37 | - |  |  |  | generic | the nth day of a named month, `#`/`M`, 1..31 or `L` |
| cal_family:week | supported | SEM-37 | - |  |  |  | generic | the nth week of the year, `#`/`M`/`X`, 1..53 or `L` |
| cal_family:week_parity | supported | SEM-37 | - |  |  |  | generic | every even (`E`) or odd (`O`) week of the year |
| cal_family:weekd | supported | SEM-37 | - |  |  |  | generic | the nth day of the week, from the start (`#`), the end (`M`) or excluded (`X`), 1..7 or `L` |
| cal_family:wekr | supported | SEM-37 | - |  |  |  | generic | the nth week of the year with weeks starting on the anchor day, a digit 1..7 (Monday..Sunday) or a day name, `#`/`M`/`X`, 1..53 or `L`; the wekr-first-week switch places week 1 |
| cal_family:workd | supported | SEM-37 | - |  |  |  | generic | the nth workday of the month, counted from the start (`#`) or the end (`M`), 1..31 or `L` |
| cal_family:workdx | refused | autocal._parse_token, SEM-37 | - |  |  |  | generic | an excluded workday ordinal whose text contradicts its month-scoped siblings; refused rather than guessed, because no sane default exists |

### cal_operator

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_operator:& | supported | SEM-37, DL-60 | - |  |  |  | generic | intersects two operands |
| cal_operator:&#flat-precedence | provisional | SEM-37, DL-59 | Q8d | yes | Q8b / Q8c / Q8d |  | none | & and \| evaluate flat left-to-right, with no precedence between them |
| cal_operator:( | supported | SEM-37, DL-60 | - |  |  |  | generic | groups a subexpression |
| cal_operator:) | supported | SEM-37, DL-60 | - |  |  |  | generic | closes a grouped subexpression |
| cal_operator:, | supported | SEM-37, DL-60 | - |  |  |  | generic | separates the rules of one calendar |
| cal_operator:,#list-union | provisional | SEM-37, DL-59 | Q8d | yes | Q8b / Q8c / Q8d |  | none | the rules of one calendar union; an exclusion-only rule subtracts from that union |
| cal_operator:and | supported | SEM-37, DL-60 | - |  |  |  | generic | the word synonym of `&` |
| cal_operator:and#word-synonym | supported | SEM-37, DL-58 | - |  |  |  | none | AND is an exact synonym of &; the word form was verified, unlike OR |
| cal_operator:not | supported | SEM-37, DL-60 | - |  |  |  | generic | complements its operand |
| cal_operator:or | supported | SEM-37, DL-60 | - |  |  |  | generic | the word synonym of `\|` |
| cal_operator:or#word-synonym | provisional | SEM-37, DL-59 | Q8d | yes | Q8b / Q8c / Q8d |  | none | OR is pinned as an exact synonym of \| |
| cal_operator:x | supported | SEM-37, DL-60 | - |  |  |  | generic | the X- prefix reads a token as its complement |
| cal_operator:{ | supported | SEM-37, DL-60 | - |  |  |  | generic | the observed brace spelling of `(` |
| cal_operator:\| | supported | SEM-37, DL-60 | - |  |  |  | generic | unions two operands |
| cal_operator:\|#flat-precedence | provisional | SEM-37, DL-59 | Q8d |  | Q8b / Q8c / Q8d |  | none | & and \| evaluate flat left-to-right, with no precedence between them |
| cal_operator:} | supported | SEM-37, DL-60 | - |  |  |  | generic | the observed brace spelling of `)` |

### cal_action

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_action:holiday:n | supported | SEM-38 | - |  |  |  | generic | replace the holiday with the NEXT CALENDAR DAY, even if that day is itself a holiday or a non-workday |
| cal_action:holiday:o | supported | SEM-38 | - |  |  |  | generic | restrict to holidays: a generated day that is not a holiday is dropped |
| cal_action:holiday:p | supported | SEM-38 | - |  |  |  | generic | walk BACKWARD to the previous non-holiday workday and use that date |
| cal_action:holiday:s | supported | SEM-38 | - |  |  |  | generic | keep the holiday unchanged, and shield it from the non_workday action |
| cal_action:holiday:w | supported | SEM-38 | - |  |  |  | generic | walk FORWARD to the next non-holiday workday and use that date |
| cal_action:non_workday:n | supported | SEM-38 | - |  |  |  | generic | replace the date with the next workday that is also not a holiday |
| cal_action:non_workday:n#target-recheck | provisional | SEM-38, DL-59 | Q8c | yes | Q8b / Q8c / Q8d |  | none | a replacement target is final: the date-conditions are not re-checked and a replaced date never re-enters the other category. The categories differ in what they avoid -- a holiday walk skips holidays, a non_workday walk does not, so non_workday W/P can land on one |
| cal_action:non_workday:o | supported | SEM-38 | - |  |  |  | generic | restrict to non-workdays: a generated day that IS a workday is dropped |
| cal_action:non_workday:p | supported | SEM-38 | - |  |  |  | generic | walk BACKWARD to the previous workday and use that date |
| cal_action:non_workday:s | supported | SEM-38 | - |  |  |  | generic | keep the date unchanged; the day is generated as it falls |
| cal_action:non_workday:w | supported | SEM-38 | - |  |  |  | generic | walk FORWARD to the next workday and use that date |

### cal_workday_form

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_workday_form:all | supported | SEM-36, DL-60 | - |  |  |  | generic | the observed `all` serialization makes every day of the week a workday |
| cal_workday_form:codes | supported | SEM-36 | - |  |  |  | generic | a comma list of two- or three-letter day codes; it is also the fallthrough form, so an unrecognized day is refused here |
| cal_workday_form:mask | supported | SEM-36 | - |  |  |  | generic | the positional seven-character `{X\|.}` mask reads Monday first |

### cal_row_form

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| cal_row_form:date | supported | SEM-36, DL-58 | - |  |  |  | generic | a bare date row fires at 00:00, the vendor's firing time for a job with no start_times of its own |
| cal_row_form:hh:mm | supported | SEM-36 | - |  |  |  | generic | a minute-grained time tail becomes the row's tick |
| cal_row_form:hh:mm:ss | supported | SEM-36, DL-60 | - |  |  |  | generic | the observed export's seconds tail is accepted and truncated to the minute, because ticks are minute-grained |

### event

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| event:CLEAR_SCHEDULE_FAULT | refused | oracle.Oracle._dispatch, DL-592 | - |  |  |  | generic | rehearsal cannot supply the required job revision; the control protocol takes the current revision and tests the repaired schedule before clearing |
| event:DISARM | supported | ir-design ss7 | - |  |  |  | generic | drops a latched tick; no status moves, nothing wakes |
| event:FORCE_STARTJOB | supported | ir-design ss7, DL-247 | - |  |  |  | generic | starts a job past its condition gate and its machine's load limit; on a non-live ON_ICE or ON_HOLD job it clears that flag first, like an OFF_ICE/OFF_HOLD, then starts it (DL-243); named resources still gate it |
| event:KILLJOB | supported | ir-design ss7 | - |  |  |  | generic | terminates a running job, or dequeues and terminates a queued one; on a job that is neither, one EVENT_IGNORED trace line and nothing else moves |
| event:KILLJOB#queued | provisional | DL-50, oracle.Oracle._w_kill_waiter | Qr5 |  |  |  | none | killing a queued job dequeues it, consumes its arm and TERMINATEs it |
| event:MUST_COMPLETE_ALARM | supported | SEM-34 | - |  |  |  | generic | emitted when a must_complete deadline passes before the run its tick asked for completed, including a run that never began (DL-248) |
| event:MUST_START_ALARM | supported | SEM-34 | - |  |  |  | generic | emitted when a must_start deadline passes with no new run; no status moves |
| event:OFF_HOLD | supported | SEM-21, DL-599 | - |  |  |  | generic | releases a hold, leaving an idle manual command or box ready for STARTJOB |
| event:OFF_ICE | supported | ir-design ss7, SEM-20 | - |  |  |  | generic | un-ices a job; conditions are deliberately NOT re-evaluated. Under off-ice-in-running-box=next-run, the default, a member of a RUNNING box that has not run there sits that run out |
| event:OFF_NOEXEC | supported | ir-design ss7, DL-254 | - |  |  |  | generic | clears the noexec flag; on a box, on every job it holds at every level |
| event:ON_HOLD | supported | ir-design ss7, DL-254 | - |  |  |  | generic | holds a job: it stays startable but does not start; ignored on a STARTING or RUNNING job (DL-254) |
| event:ON_ICE | supported | ir-design ss7, DL-254, DL-285, SEM-11 | - |  |  |  | generic | ices a job: an ordinary downstream atom follows the vendor ON_ICE table (s/d/n true, f/t/exitcode false), a lookback-qualified atom reads satisfied regardless, and it never runs on a plain start (DL-243); ignored on a STARTING or RUNNING job (DL-254); on a member that has not run in its RUNNING box and holds no live or queued job, a completion moment for that box and its RUNNING ancestors (DL-285, DL-304); a box started with every direct member iced completes at its start under box-start-all-members-out=complete, the default (SEM-11) |
| event:ON_ICE#armed | provisional | SEM-20, oracle.Oracle._w_ice_on | Q3d | yes | Q3d |  | none | a pre-existing arm survives the ice round trip untouched |
| event:ON_ICE#lookback atom | provisional | SEM-20, DL-243, semantics.iced_atom_truth | Q10 | yes |  |  | none | a LOOKBACK-qualified atom on an iced job reads true, lookback ignored, as the AutoSys 24.2 condition attribute page states; an ORDINARY atom (no lookback) follows the Start Conditions on-ice table, which does not separate lookback atoms, so which page a live instance follows stays open. The ice-lookback=ordinary switch selects the table's reading (DL-252) |
| event:ON_ICE#queued | provisional | DL-50, oracle.Oracle._w_iced_waiter | Qr5 |  |  |  | none | icing a queued job dequeues it and settles it INACTIVE now, rather than leaving it in QUE_WAIT |
| event:ON_ICE#running | supported | SEM-20, DL-254, oracle.Oracle._oob_ignored | - |  |  |  | none | ON_ICE sent to a STARTING or RUNNING job is ignored: no flag, no wake, one EVENT_IGNORED trace line; the run completes and reads normally |
| event:ON_NOEXEC | supported | ir-design ss7, DL-254 | - |  |  |  | generic | marks a job as not executing; it completes without running. It clears a hold and takes a queued job out of the queue, then retries the start; on a box it sets the box INACTIVE with every job it holds and flags every level. Ignored on an iced job, a RUNNING job, a STARTING non-box job and a box holding an iced, live or queued job (DL-254) |
| event:RELEASE_RESOURCE | supported | ir-design ss7, DL-256 | - |  |  |  | generic | frees every resource unit a job that is not running still holds and wakes the waiters; no status moves |
| event:SEND_SIGNAL | refused | runner_stops.EngineStops.signal_refusal, DL-586 | - |  |  |  | generic | a rehearsal has no process to signal: the engine refuses the event with job_not_running and the rehearsal fails; on a running engine the oracle takes it as a no-op and the engine writes the signals to the attempt's wrapper |
| event:SET_GLOBAL | supported | ir-design ss7, SEM-08 | - |  |  |  | generic | stores a value, or with the value DELETE removes the global so that it reads as never set (SEM-08); either wakes every job whose condition reads the global |
| event:STARTJOB | supported | ir-design ss7 | - |  |  |  | generic | a schedule tick or operator start; it arms must_start whether or not it starts |
| event:STATUS | supported | ir-design ss7 | - |  |  |  | generic | sets a job's status and wakes every job whose condition names it; INACTIVE on a box cascades to every job it contains (SEM-18) |
| event:TIMER | supported | ir-design ss7 | - |  |  |  | generic | a due deadline or deferred start firing off the timer heap |

### status

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| status:FAILURE | supported | ir-design ss7 | - |  |  |  | generic | a terminal verdict; SEM-09 decides it from the exit code |
| status:INACTIVE | supported | ir-design ss7 | - |  |  |  | generic | the resting status; a live job driven back to it releases everything it held |
| status:QUE_WAIT | supported | ir-design ss7 | - |  |  |  | generic | the start cleared its condition gate but not its capacity gate |
| status:RUNNING | supported | ir-design ss7 | - |  |  |  | generic | the command is live and holds whatever capacity it acquired |
| status:STARTING | supported | ir-design ss7 | - |  |  |  | generic | the gate has cleared and the adapter has been handed the run |
| status:SUCCESS | supported | ir-design ss7 | - |  |  |  | generic | a terminal verdict; SEM-09 decides it from the exit code |
| status:TERMINATED | supported | ir-design ss7 | - |  |  |  | generic | a kill that actually happened, never inferred from a missing record |

### timer

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| timer:deferred_cause | supported | PR-09, oracle.Oracle._schedule_timer | - |  |  |  | generic | the fourth timer shape: a run_window-deferred start replaying its own provenance; with `rescan_run` it resumes queued-recheck's scan for an eligible day instead of attempting a start (DL-257) |
| timer:must_complete | supported | PR-09, oracle.Oracle._schedule_timer | - |  |  |  | generic | armed by the schedule tick; it raises MUST_COMPLETE_ALARM if the run the tick asked for has not completed (DL-248) |
| timer:must_start | supported | PR-09, oracle.Oracle._schedule_timer | - |  |  |  | generic | armed by the schedule tick; it raises MUST_START_ALARM if no new run began |
| timer:term_run_time | supported | PR-09, oracle.Oracle._schedule_timer | - |  |  |  | generic | armed by the start; it TERMINATEs a run still live at the deadline; zero means no limit and arms no timer (DL-241) |

### profile_field

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| profile_field:as_machine | supported | DL-122, DL-52 | - |  |  |  | generic | the machine names this runner answers to, sorted and de-duplicated |
| profile_field:default_tz | supported | DL-122, SEM-35 | - |  |  |  | generic | the zone a job with no timezone of its own is read in |
| profile_field:fw_default_interval_us | supported | runner-design ss6, DL-122 | - |  |  |  | generic | the poll interval an FW job with no watch_interval uses |
| profile_field:fw_default_interval_us#rounding | provisional | runner_startup.wire_from_profile, DL-122 | - |  |  |  | none | no shipped surface sets a value that is not whole seconds. A hand-pinned one is wired rounded half to even (at least 1 s), not at the pinned interval, and resume refuses it as profile drift. No label was opened for the conversion |
| profile_field:job_env | supported | DL-447, runner_environment.validate_job_env | - |  |  |  | generic | literal job environment overrides applied through configuration revisions; instance variables come exclusively from this map |
| profile_field:job_exec | supported | runtime_policy.not_exec, DL-586 | - |  |  |  | generic | a command that is one program by its absolute path with plain arguments runs as exec COMMAND, so SEND_SIGNAL reaches the program; later launches take updates |
| profile_field:job_profile | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | site profile is sourced before the job profile |
| profile_field:job_shell | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | selected shell runs the attempt script with -c |
| profile_field:kill_signals | supported | DL-462, DL-576, runner_stops.EngineStops.stop | - |  |  |  | generic | ordered KILLJOB signals, five seconds apart, sent by the wrapper; later kills take policy updates |
| profile_field:machine_policy | supported | DL-122, DL-49 | - |  |  |  | generic | how the one ambiguous machine verdict resolves |
| profile_field:semantics | supported | DL-122, runner-design ss8a, DL-252 | - |  |  |  | generic | explicit semantic-switch overrides only, an explicit default normalized away; written {} when there is none |
| profile_field:set_job_attribute_environmentals | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | controls generated job attribute environment variables |
| profile_field:std_file_mode | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | unprefixed explicit outputs use the selected append or truncate mode; default logs append |
| profile_field:tz_aliases | supported | DL-122, DL-62 | - |  |  |  | generic | the site-local zone-name table; a name only it resolves fails without it |

### profile_alt

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| profile_alt:machine_policy=local-eligible | supported | runner-design ss8, DL-49 | - |  |  |  | generic | only a MIXED pool runs here, with a warning that pool placement was ignored; a foreign or unreadable machine still refuses |
| profile_alt:machine_policy=strict | supported | runner-design ss8, DL-49 | - |  |  |  | generic | a job whose machine does not resolve local is refused |
| profile_alt:semantics.box-start-all-members-out=complete | supported | runner-design ss8a, SEM-11 | - |  |  |  | generic | the default: a box whose start leaves no member in the run, every direct member on ice or no members, completes at its start through the completion door |
| profile_alt:semantics.box-start-all-members-out=wait | supported | runner-design ss8a, SEM-11 | - |  |  |  | generic | a box whose start leaves no member in the run stays RUNNING until an operator acts |
| profile_alt:semantics.box-terminator-on-terminated=false | supported | runner-design ss8a, SEM-14 | - |  |  |  | generic | only a box_terminator member that ends FAILURE terminates its running box; one that ends TERMINATED leaves it running |
| profile_alt:semantics.box-terminator-on-terminated=true | supported | runner-design ss8a, SEM-14 | - |  |  |  | generic | the default and the vendor's: a box_terminator member that ends FAILURE or TERMINATED terminates its running box |
| profile_alt:semantics.dst-start-times=fold0 | supported | runner-design ss8a, SEM-32, DL-260 | - |  |  |  | generic | start_times and start_mins convert at PEP 495 fold=0: a repeated wall time fires once, in the first pass, and every missing one fires past the gap |
| profile_alt:semantics.dst-start-times=vendor | supported | runner-design ss8a, SEM-32, DL-260 | - |  |  |  | generic | the default: on a one-hour DST change at 02:00 local, start_times in the repeated hour fire in the second pass, start_mins in both passes, and the first start time in the missing hour fires at 03:00 plus its minute as seconds; later ones and missing-hour start_mins ticks do not fire |
| profile_alt:semantics.fw-existence=immediate | supported | runner-design ss6, ss8a, ss15 E6, DL-250, DL-258 | - |  |  |  | generic | the vendor reading: with no positive watch_file_min_size, a qualifying original first poll completes immediately; later arrivals require two stable polls under runner-design ss6 |
| profile_alt:semantics.fw-existence=stable | supported | runner-design ss6, ss8a, ss15 E6, DL-258 | - |  |  |  | generic | the default: two stable qualifying polls under runner-design ss6; exact paths without sampled history compare size, wildcards and sampled runs compare five metadata fields per pathname (DL-461, DL-467), like a job with a positive minimum size |
| profile_alt:semantics.ice-lookback=ordinary | supported | runner-design ss8a, SEM-20, DL-243, DL-252 | - |  |  |  | generic | the qualifier is dropped on an iced predecessor and the ordinary on-ice table applies: s, d, n true; f, t, exitcode false |
| profile_alt:semantics.ice-lookback=true | supported | runner-design ss8a, SEM-05, DL-252 | - |  |  |  | generic | the default: a lookback-qualified atom on an iced predecessor reads true, every atom kind, lookback ignored |
| profile_alt:semantics.idle-box-iced-member=ignore | supported | runner-design ss8a, SEM-15 | - |  |  |  | generic | the default: a box that is not running re-derives its status without an iced member that is out of the run, so a completed box does not flip when a job inside an iced subbox, or an iced member given a status, ends later |
| profile_alt:semantics.idle-box-iced-member=vote | supported | runner-design ss8a, SEM-15 | - |  |  |  | generic | a box that is not running re-derives its status from an iced member's own status too, so a completed box can flip through it |
| profile_alt:semantics.off-ice-in-running-box=next-run | supported | runner-design ss8a, SEM-20, SEM-11 | - |  |  |  | generic | the default and the vendor's: a member taken off ice while its box runs, before it ran there, sits that run out; a plain start of it is refused, the box completes without it while it reads INACTIVE, and FORCE_STARTJOB still starts it |
| profile_alt:semantics.off-ice-in-running-box=same-run | supported | runner-design ss8a, SEM-20 | - |  |  |  | generic | a member taken off ice while its box runs re-enters that run: it may start on its condition's next edge, and the box waits for it |
| profile_alt:semantics.queued-recheck=0 | supported | runner-design ss8a, DL-50, DL-257 | - |  |  |  | generic | the default: a job leaving QUE_WAIT starts without re-checking its condition, run_window or calendars |
| profile_alt:semantics.queued-recheck=1 | supported | runner-design ss8a, DL-257 | - |  |  |  | generic | a job leaving QUE_WAIT re-checks its condition, run_window and exclude_calendar; on a failure it goes INACTIVE without starting, its arm cleared. A member of a running box that fails its condition waits unresolved: with no date conditions it starts on its condition's next edge, with them on its next tick in that box run. A run_window failure takes DL-246's skip or deferral; a day failure of a job with no ticks is deferred to its next eligible window opening |
| profile_alt:semantics.queued-recheck=2 | supported | runner-design ss8a, DL-257 | - |  |  |  | generic | as 1, and a job leaving QUE_WAIT on a day that is not a run day by its run_calendar or days_of_week does not start |
| profile_alt:semantics.renewable-free=A | supported | runner-design ss8a, DL-50, DL-256 | - |  |  |  | generic | a renewable request with no FREE frees its units on every completion, dsl41's reading before DL-256 |
| profile_alt:semantics.renewable-free=Y | supported | runner-design ss8a, DL-256 | - |  |  |  | generic | the default and the vendor's: a renewable request with no FREE frees on SUCCESS only and holds its units after FAILURE or TERMINATED |
| profile_alt:semantics.wekr-first-week=first-full | supported | runner-design ss8a, SEM-37, DL-259 | - |  |  |  | generic | the default: a WEKR token's week 1 starts on the first anchor day on or after January 1, and the days before it are in no numbered week |
| profile_alt:semantics.wekr-first-week=partial | supported | runner-design ss8a, SEM-37, DL-259 | - |  |  |  | generic | a WEKR token's week 1 runs from January 1 to the day before the first anchor day; unless January 1 is the anchor day, every week number is one higher |
| profile_alt:std_file_mode=append | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | default mode for unprefixed explicit outputs; default logs always append |
| profile_alt:std_file_mode=truncate | supported | runtime_policy.RuntimePolicySettings, DL-492 | - |  |  |  | generic | default mode for unprefixed explicit outputs; default logs always append |

### adapter_outcome

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| adapter_outcome:Failed | supported | runner-design ss6 | - |  |  |  | generic | a completion with no raw exit code; the engine injects STATUS FAILURE with the cause |
| adapter_outcome:Failed=interrupted | provisional | runner_attempts.follow_up_plan, DL-424 | E7 | yes |  |  | generic | an interrupted attempt of a job named in non-idempotent.toml, an unobservable one included, feeds FAILURE before the job is put ON_HOLD with the evidence; an idempotent job's unobservable attempt is run again, so E7's FAILURE default no longer applies to an attempt the interruption rule reaches (DL-424) |
| adapter_outcome:Failed=malformed status record: outcome 'exited' with exit_code={} | refused | runner_adapters.decode_spool_record, runner_adapters.outcome_from_status | - |  |  |  | generic | an 'exited' record with no exit code from 0 to 255 is refused by the spool reader and gives no outcome (DL-582); the mapping's truthful FAILURE stays the last guard, never something a downstream success could consume |
| adapter_outcome:Failed=spawn failed: {} | supported | runner_adapters.outcome_from_status | - |  |  |  | generic | the wrapper recorded that the spawn itself failed; the run never started |
| adapter_outcome:Failed=unrecognized status record outcome {} | refused | runner_adapters.decode_spool_record, runner_adapters.outcome_from_status | - |  |  |  | generic | a status record whose outcome the protocol does not define is refused by the spool reader and gives no outcome, never guessed (DL-582); the mapping's FAILURE stays the last guard |
| adapter_outcome:Failed=wrapper_spawn_failed | supported | runner_attempts.oracle_input_for, DL-424 | - |  |  |  | generic | an attempt whose spawn failed, launched or not, feeds FAILURE; the attempt's outcome keeps the error and the wrapper's record as evidence |
| adapter_outcome:Terminated | supported | runner-design ss6, DL-41a | - |  |  |  | generic | an OBSERVED kill; the engine injects STATUS TERMINATED for it |
| adapter_outcome:Terminated#external-signal | provisional | runner_adapters | E8 | yes | E8 |  | none | a kill by an external signal is reported as TERMINATED, the same verdict an oracle-ordered kill gets |
| adapter_outcome:Terminated=<dynamic:outcome_from_status> | supported | runner_adapters.outcome_from_status, DL-41a | - |  |  |  | generic | a signaled status record carries its signal into the TERMINATED verdict; a terminated record names a stop, which the interruption rule takes, or the spawn-record failure, which ends as spawn_failed (DL-582) |
| adapter_outcome:int | supported | runner-design ss6, SEM-09 | - |  |  |  | generic | a raw exit code; the SUCCESS/FAILURE verdict over it stays oracle-side |

### wrapper_outcome

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| wrapper_outcome:exited | supported | runner-design ss6, wrapper-protocol ss3, SEM-09 | - |  |  |  | generic | the command ended on its own; the raw exit code goes to the oracle and SEM-09 decides the verdict |
| wrapper_outcome:exited#no-exit-code | refused | runner_adapters.decode_spool_record, runner_adapters.outcome_from_status | - |  |  |  | none | an 'exited' record whose exit_code is not an integer from 0 to 255 is refused by the spool reader and gives no outcome (DL-582), never anything a success-dependent downstream could consume |
| wrapper_outcome:signaled | supported | runner-design ss6, DL-41a | - |  |  |  | generic | the command was killed by a signal; the engine injects STATUS TERMINATED because a kill actually happened |
| wrapper_outcome:spawn_failed | supported | runner-design ss6 | - |  |  |  | generic | /bin/sh could never be spawned; the engine injects STATUS FAILURE and the run never started |
| wrapper_outcome:terminated | supported | wrapper-protocol ss3, DL-424, DL-429 | - |  |  |  | generic | the lifeline was lost, with the command's end inside observed; stopped{lifeline} follows the interruption rule: replace an idempotent attempt, hold a marked job or a run at its attempt limit, or preserve the oracle end |

### event_source

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| event_source:adapter | supported | ir-design ss7, DL-68, runner.Engine._enqueue | - |  |  |  | generic | the event is a live adapter completion -- the stamp that subjects it to the ss4 stale gate; it is the DEFAULT provenance of an engine-raised input |
| event_source:control | supported | ir-design ss7, DL-68, runner.Engine.inject | - |  |  |  | generic | the event crossed the ss10 control socket, or a rehearsal script stood in for one; it is not something the engine raised itself |
| event_source:reconcile | supported | ir-design ss7, DL-68, runner.Engine.perform_plan | - |  |  |  | generic | the completion came from resolving an incomplete run at restart, not from a live adapter; it still goes through the ss4 stale gate |
| event_source:scheduler | supported | ir-design ss7, DL-68, runner.Engine.run_until_quiescent | - |  |  |  | generic | the start came from a calendar tick, so a journal reader can tell it from an operator's sendevent |

### trace_marker

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| trace_marker:DISARM | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | an explicit journaled disarm: the latched tick is dropped and nothing else moves |
| trace_marker:EVENT_IGNORED | supported | ir-design ss7, DL-254, oracle.Oracle._oob_ignored, oracle.Oracle._w_flag_ignored, oracle.Oracle._w_kill_ignored | - |  |  |  | generic | an ON_ICE, ON_HOLD or ON_NOEXEC the vendor ignores for the job's status, or a KILLJOB on a job that is not running or queued; nothing else moves |
| trace_marker:MUST_COMPLETE_ALARM | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the must_complete deadline passed before the run its tick asked for completed; no status moved |
| trace_marker:MUST_START_ALARM | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the must_start deadline passed with no new run; no status moved |
| trace_marker:OFF_HOLD | supported | SEM-21, DL-599 | - |  |  |  | generic | the hold is released, leaving an idle manual command or box ready for STARTJOB |
| trace_marker:OFF_ICE | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the ice is cleared; conditions are deliberately NOT re-evaluated |
| trace_marker:OFF_NOEXEC | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the noexec flag is cleared |
| trace_marker:ON_HOLD | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the job is held: it stays startable but no start goes through |
| trace_marker:ON_ICE | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the job is iced: an ordinary downstream atom follows the vendor ON_ICE table (s/d/n true, f/t/exitcode false), a lookback-qualified atom reads satisfied regardless, and it never runs on a plain start (DL-243) |
| trace_marker:ON_NOEXEC | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | the job is marked not-executing; it completes without running |
| trace_marker:RELEASE_RESOURCE | supported | ir-design ss7, DL-256, oracle.Oracle._record | - |  |  |  | generic | the operator returns the units the job still held to the pool; a recorded no-op when the job holds nothing or is running |
| trace_marker:RUN_WINDOW_DEFER | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | a start outside the run_window, closer to the next opening, was queued for it |
| trace_marker:RUN_WINDOW_SKIP | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | a start outside the run_window, closer to the previous close, was dropped; the job reads INACTIVE (DL-246) |
| trace_marker:SCHED_ARM | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | a schedule tick that could not start the job latched instead |
| trace_marker:SCHED_DISARM | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | an unconsumed member arm died with the box run that armed it |
| trace_marker:SCHED_NO_START | supported | DL-591, oracle.Oracle._warn_stranded_edits | - |  |  |  | generic | a dated member lost its start path and its running box still waits for it |
| trace_marker:START_REFUSED | supported | ir-design ss7, oracle.Oracle._record | - |  |  |  | generic | a start request the oracle declined, with the reason it declined it |

### preflight_code

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| preflight_code:auto-delete | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | automatic deletion is refused |
| preflight_code:calendar | refused | runner_preflight._calendar_preflight, DL-56 | - |  |  |  | generic | a calendar the scheduler cannot read or that can never fire refuses the run |
| preflight_code:chk-files | refused | runner_preflight._execution_input_preflight, DL-240 | - |  |  |  | generic | chk_files on a non-BOX job is carried but the pre-start disk-space gate is never evaluated, so real execution refuses the run |
| preflight_code:envvars | refused | runner_preflight._execution_input_preflight, DL-240 | - |  |  |  | generic | envvars on a CMD job's ExecSpec is carried but the adapter never applies it to the child environment, so real execution refuses the run |
| preflight_code:external-instance | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | cross-instance conditions are refused for real execution |
| preflight_code:fw-execution | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | file-watcher profiles and streams are refused |
| preflight_code:global-substitution | refused | runner_preflight._execution_input_preflight, DL-240 | - |  |  |  | generic | a $$NAME site on an exec_ field is carried but never substituted, so the literal text would be used; real execution refuses the run |
| preflight_code:heartbeat-unsupported | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | positive heartbeat intervals are refused |
| preflight_code:job-class | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | unqualified job classes are refused |
| preflight_code:job-type | refused | runner_preflight._job_type_preflight | - |  |  |  | unreachable | a job_type with no adapter refuses the run; no JIL reaches this gate, because lowering already refuses every type outside CMD/BOX/FW |
| preflight_code:known-unsupported | supported | lint.rule_known_unsupported, DL-53, DL-466 | - |  |  |  | generic | requested inert attributes warn once per job attribute across jobs and once per other record and attribute (DL-530); neutral values stay quiet |
| preflight_code:machine | refused | runner_preflight._machine_preflight, DL-49 | - |  |  |  | generic | a job whose machine does not resolve to this host refuses the run: there is no remote fabric |
| preflight_code:machine-mixed | supported | runner_preflight._machine_preflight, DL-49 | - |  |  |  | generic | a pool with some members here and some elsewhere runs here under local-eligible, with a warning that pool placement was ignored |
| preflight_code:n-retrys | refused | runtime_policy.job_policy | - |  |  |  | generic | retry counts outside 0 through 20 refuse (DL-466) |
| preflight_code:notification-hook | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | enabled notifications require a configured hook |
| preflight_code:notification-unsupported | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | unqualified notification templates and filters are refused |
| preflight_code:oracle | refused | runner_preflight._oracle_preflight | - |  |  |  | unreachable | an oracle that will not construct over this catalog refuses the run; no JIL reaches this gate, because lowering builds no such catalog |
| preflight_code:owner | refused | runner_preflight._owner_preflight | - |  |  |  | generic | an owner other than the invoking user refuses the run: there is no setuid |
| preflight_code:permission | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | per-job permissions are refused |
| preflight_code:profile | refused | runner_preflight.execution_policy_preflight | - |  |  |  | generic | an unreadable profile is refused |
| preflight_code:resources | refused | runner_preflight._resource_preflight, DL-50 | - |  |  |  | generic | a resource the oracle cannot model faithfully refuses the run |
| preflight_code:runtime-attribute | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | out-of-range or malformed runtime attributes are refused |
| preflight_code:runtime-variable | refused | runner_preflight.runtime_variable_preflight, DL-447 | - |  |  |  | generic | unavailable variables or unsupported dollar syntax in stream paths refuse real execution; variable-bearing watch_file is refused |
| preflight_code:shell | refused | runner_preflight.execution_policy_preflight | - |  |  |  | generic | unsupported JIL shell is refused |
| preflight_code:skeleton-cycle | supported | runner_preflight._skeleton_cycle_preflight, DL-13 | - |  |  |  | generic | a cycle in the AND-success skeleton is legal AutoSys; it warns and disables `plan` rather than refusing the run |
| preflight_code:std-file | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | invalid stream prefixes and targets are refused |
| preflight_code:timezone | refused | runner_preflight._timezone_preflight, SEM-35 | - |  |  |  | generic | a timezone name the SEM-35 ladder cannot resolve refuses the run |
| preflight_code:ulimit | refused | runner_preflight.execution_policy_preflight | - |  |  |  | generic | invalid resource limits are refused |
| preflight_code:watch-pattern | refused | runner_preflight.execution_policy_preflight, runtime_policy.job_policy | - |  |  |  | generic | unsupported watcher patterns are refused |

### demand_mode

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| demand_mode:acquire | supported | DL-50, capacity.requirement_demand | - |  |  |  | generic | the start HOLDS its units until the release policy gives them back; a bucket short of them queues the job in QUE_WAIT |
| demand_mode:gate | supported | DL-50, capacity.requirement_demand | - |  |  |  | generic | a threshold check only (res_type T): the level is read, nothing is held and so nothing is ever released |

### machine_verdict

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| machine_verdict:error | refused | runner_preflight.resolve_machine, DL-49 | - |  |  |  | generic | a machine definition the resolver cannot read -- no type, an empty pool, a nested or undefined member -- is refused, never guessed |
| machine_verdict:foreign | supported | DL-49, DL-52 | - |  |  |  | generic | the job's machine resolves elsewhere; the verdict is modelled and `preflight_code:machine` is the ERROR it becomes -- one behaviour, read once as a verdict and once as a refusal |
| machine_verdict:local | supported | DL-49, DL-52 | - |  |  |  | generic | the job's machine resolves to a name this runner answers to, so it runs here |
| machine_verdict:mixed | supported | DL-49 | - |  |  |  | generic | a pool with members on both sides; the machine policy decides whether it runs here |

### literal_alt

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| literal_alt:And.kind=and | supported | SEM-03, ir-design ss3 | - |  |  |  | generic | the discriminator that makes an AND node readable back from JSON |
| literal_alt:CalendarIR.kind=extended | supported | SEM-36, DL-36 | - |  |  |  | generic | a calendar of rules; `compile_calendar` reads it and refuses a standard one |
| literal_alt:CalendarIR.kind=standard | supported | SEM-36, DL-36 | - |  |  |  | generic | a calendar of date rows; `standard_days` reads it and `holcal` requires it |
| literal_alt:CatalogIR.ir_version=0.4 | supported | ir-design ss4 | - |  |  |  | generic | the IR version stamped on every catalog; a reader that meets another refuses |
| literal_alt:ExecSpec.kind=cmd | supported | SEM-10, ir-design ss4 | - |  |  |  | generic | the discriminator that selects the command exec spec |
| literal_alt:ExitCodeAtom.kind=exitcode | supported | SEM-02, ir-design ss3 | - |  |  |  | generic | the discriminator of an exit-code atom |
| literal_alt:FwSpec.kind=fw | supported | SEM-10, ir-design ss4 | - |  |  |  | generic | the discriminator that selects the file-watcher exec spec |
| literal_alt:GlobalAtom.kind=global | supported | SEM-08, ir-design ss3 | - |  |  |  | generic | the discriminator of a global-variable atom |
| literal_alt:Or.kind=or | supported | SEM-03, ir-design ss3 | - |  |  |  | generic | the discriminator that makes an OR node readable back from JSON |
| literal_alt:Paren.kind=paren | supported | SEM-03, ir-design ss3 | - |  |  |  | generic | the discriminator that keeps explicit grouping in the model |
| literal_alt:PreflightItem.severity=ERROR | supported | runner-design ss8 | - |  |  |  | generic | the finding refuses the run |
| literal_alt:PreflightItem.severity=WARN | supported | runner-design ss8 | - |  |  |  | generic | the finding is printed and journaled, and the run goes ahead |
| literal_alt:ProtectedRun.phase=stopping | supported | DL-593 | - |  |  |  | generic | identifies an attempt whose physical stop is already in progress |
| literal_alt:ProtectedRun.phase=terminal | supported | DL-593 | - |  |  |  | generic | identifies a recorded outcome whose terminal step remains due |
| literal_alt:ResolvedTz.how=city | supported | SEM-35 | - |  |  |  | generic | the unique-city default, which applies ONLY when the estate supplied no alias table at all |
| literal_alt:ResolvedTz.how=map | supported | SEM-35, DL-62 | - |  |  |  | generic | the name resolved through the estate's ujo_timezones alias table, chained at most five hops with an OS lookup per hop |
| literal_alt:ResolvedTz.how=os | supported | SEM-35 | - |  |  |  | generic | the zone name resolved straight out of the OS database |
| literal_alt:ResolvedTz.how=posix | supported | SEM-35 | - |  |  |  | generic | a POSIX fixed-offset spelling, resolved without the zone database |
| literal_alt:SlaSpec.kind=absolute | supported | SEM-34, oracle.Oracle._slot_deadline | - |  |  |  | generic | an absolute must_*_times, 00:00-71:59, arms its alarm timer at the slot's must time (DL-253) |
| literal_alt:SlaSpec.kind=relative | supported | SEM-34, oracle.Oracle._slot_deadline | - |  |  |  | generic | a relative `+n` must_*_times is what arms the alarm timer |
| literal_alt:StatusAtom.kind=status | supported | SEM-02, ir-design ss3 | - |  |  |  | generic | the discriminator of a job-status atom |
| literal_alt:TimerSpec.source=calendar | supported | DL-58 | - |  |  |  | generic | the ticks are calendar row times, 00:00 for a generated day, converted at fold=0 whatever dst-start-times says |
| literal_alt:TimerSpec.source=start_mins | supported | SEM-32, DL-260 | - |  |  |  | generic | the ticks are the job's start_mins in every hour, converted under dst-start-times |
| literal_alt:TimerSpec.source=start_times | supported | SEM-32, DL-260 | - |  |  |  | generic | the ticks are the job's start_times, converted under dst-start-times |

### runtime

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| runtime:box-start-all-members-out | provisional | SEM-11, oracle.Oracle._window_pass | Q15 | yes | Q15 |  | none | a box whose start leaves no member in the run, every direct member on ice or no members, completes at its start; no vendor sentence names the case, and box-start-all-members-out=wait keeps it RUNNING |
| runtime:calendar-nesting-cap | refused | autocal._parse_rule | - |  |  | 100 levels | none | a rule nested deeper than 100 levels is refused; the bound is the parser's own recursion budget, not a documented vendor limit |
| runtime:calendar-preflight-candidates | supported | DL-57, runner_preflight._next_eligible_day | - |  |  | 732 candidates | none | the eligible-day probe advances at most 732 candidates, not 732 days: a sparse calendar's 732 candidates can span decades, so the bound is on what was examined and not on the time it covered |
| runtime:calendar-row-seconds-truncation | supported | autocal.standard_rows, DL-60 | - |  |  |  | none | a date row's seconds are dropped: ticks are minute-grained |
| runtime:empty-workday-mask | refused | autocal.compile_calendar | - |  |  |  | none | a W/P action with an all-non-workday mask has nowhere to walk and refuses the calendar before any day is generated |
| runtime:exclusion-only-compound | provisional | autocal.compile_calendar, DL-59 | Q8d | yes | Q8b / Q8c / Q8d |  | none | a compound rule with no inclusive leaf is evaluated literally as an include, which makes it near-universal |
| runtime:idle-box-iced-member | provisional | SEM-15, oracle_facts.RecomputeFacts | Q16 | yes | Q16 |  | none | a box that is not running re-derives its status without an iced member that is out of the run, as it does without an INACTIVE one; no vendor sentence names an iced member there, and idle-box-iced-member=vote reads its status |
| runtime:member-arm-scope | provisional | oracle.Oracle._w_box_disarms | Q3c | yes | Q3c |  | none | a box member's latched tick is scoped to the box run it was latched in |
| runtime:missed-tick-settlement | supported | DL-591, oracle.Oracle.resume_schedules | - |  |  |  | none | RESUME records the schedule slots missed through its downtime floor without running them |
| runtime:preflight-date-basis-utc | supported | DL-212, runner_preflight._preflight_local_day | - |  |  |  | none | the calendar probes read the run anchor on the scheduler's own ladder: the JOB's local day, else the run-level base timezone, else UTC. Preflight and the engine name the same day |
| runtime:preflight-no-start-skips-probe | supported | DL-213, runner_preflight.preflight | - |  |  |  | none | a preflight called with no run anchor takes now as the anchor, so the exhaustion and dormancy probes run on every call; a caller that wants a fixed answer passes a fixed anchor. The probe is day-granular: a last eligible day equal to the anchor's day passes even when its start times have passed |
| runtime:scan-horizon | supported | autocal._SCAN_YEARS, job_timer._EXTENDED_SCAN_DAYS | - |  |  | 60 years | none | a calendar that generates nothing within 60 years reads as exhausted; dormancy is proven within that bound only |
| runtime:send-signal-box | provisional | runner_stops.EngineStops.signal_refusal, DL-586 | Q19c | yes | Q19 |  | none | SEND_SIGNAL to a box is refused (not_a_command); the vendor names command jobs only |
| runtime:send-signal-not-running | provisional | runner_stops.EngineStops.signal_refusal, DL-586 | Q19b | yes | Q19 |  | none | SEND_SIGNAL to a job with no running attempt is refused (job_not_running) and records nothing; no vendor sentence gives the answer |
| runtime:sla-offset-broadcast | supported | SEM-34, DL-248, ir._Lowerer._sla_attr, oracle.Oracle._sla_offset | - |  |  |  | none | one relative offset broadcasts to every start slot: the vendor's relative syntax is a single +minutes applied after each start time |
| runtime:start-loop-cap | supported | job_chart.start_verdict, DL-304 | - |  |  |  | none | at most 2 nested starts of one job: a re-trigger loop that closes inside one input, a job whose own completion satisfies its condition again or a cycle of such jobs, starts each job twice; a start nested inside two starts of the same job is refused with a START_REFUSED line instead of recursing without end. Starts that follow one another are never refused |
| runtime:unsized-capacity | refused | runner_preflight._resource_preflight, DL-50 | - |  |  |  | none | preflight refuses a run over an unsized resource; a direct oracle caller bypasses that guard and runs unthrottled, and there the malformed values go quiet -- a malformed job_load reads as zero demand, a malformed priority as unset, and a malformed amount omits the bucket altogether |
| runtime:walk-cap | refused | autocal.CompiledCalendar._walk | - |  |  | 366 days | none | a W/P replacement that finds no valid day within 366 days is degenerate and refuses the calendar |

### adapter_policy

| id | class | cite | label | marker | protocol | bound | detector | effect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| adapter_policy:no-retry | passthrough | DL-485 | - |  |  |  | none | adapters and simulation never retry; the live engine retries CMD failing exits |
| adapter_policy:no-timeout | supported | runner_adapters.LocalCommandAdapter | - |  |  |  | none | the adapter imposes no timeout of its own; term_run_time is the oracle's timer |
| adapter_policy:unscripted-completion | supported | runner_adapters.FakeAdapter | - |  |  |  | none | a rehearsed run with no script entry completes instantly with exit code 0 |

<!-- register:end -->
