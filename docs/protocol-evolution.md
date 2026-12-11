# Protocol evolution — how a dialect enters service, and how it leaves

Status: **normative (DL-138).** Entries that rule parts of it include
DL-144, DL-146, DL-147, DL-150, DL-151, DL-157, DL-158, DL-168, DL-170,
DL-217, DL-227, DL-252, DL-263, DL-401, DL-438, DL-498, DL-499, DL-561, DL-562 and DL-575. A change to what this document
fixes requires a decision-log entry. Each entry is cited where it applies.

For the architect: this page fixes format tolerance, version entry and
retirement for runner protocols and durable evidence. The
[architect track](../README.md#documents) links the runtime contracts.
The [wrapper protocol](wrapper-protocol.md),
[control protocol](control-protocol.md) and [access model](access-model.md)
own their wire rules. [Runner design §7](runner-design.md#7-journal-and-recovery-e1-prod-grade)
owns recovery; this page does not define an upgrade procedure.

## 0. Why a contract and not a habit

A version field is not a compatibility promise. It records which promise was
made. Two separate questions decide every evolution step:

- **Compatibility**: what a reader does with an input it does not fully
  understand. An unknown **field** and an unsupported **version** are
  separate cases, and a protocol may answer them differently. Most do:
  tolerant rows ignore an unknown field and still refuse an unsupported
  version.
- **Lifetime**: how long an instance of the dialect can still be met. A wire
  request ends when it is answered. A durable artifact ends when the last
  **retained** copy is gone (§3 scopes that word). Operator policy can keep evidence indefinitely.

Retirement needs both answers. A dialect may be retired only when no
instance of it remains (§3), and the lifetime column decides when that is
true. For a wire row it is true as soon as the door refuses the dialect. For
a durable row it is true only when no retained root holds an instance. A
copy that arrives later from outside the retained set meets a tombstone, not
silence (§6).

The two columns stay separate. A tolerant reader is not necessarily a
long-lived one, and a long-lived artifact is not necessarily read
tolerantly. Merging the columns leads to two errors: dropping a reader while
instances are still on disk, and keeping a reader for a wire that closed
long ago.

## 1. The matrix

**One row per tolerance rule, not one row per file.** Two artifacts that a
reader treats the same share a row. Two artifacts in one directory that a
reader treats differently are two rows. A dispatcher test is written against
a row.

| Protocol / artifact set | Producer → reader | Discriminator | Unknown fields | Unsupported / absent version | Lifetime |
| --- | --- | --- | --- | --- | --- |
| SQLite store | `SqliteStore` → store readers | `meta.schema_version = 1` | Each record's own schema; this is not a field-extension promise | Foreign or missing schema refuses | Retained root |
| Engine state and snapshots | Engine → startup and replay | `meta.state_version`, snapshot `state_version`; `STATE_MACHINE_VERSION = 30` | Each payload's schema | Foreign state refuses. The start converts a cleanly stopped state-29 root by §4 (DL-424, DL-433, DL-601). | Retained store and snapshots |
| Store journal records | `Journal` → replay and history | `Record.kind`; input event `kind` | As the record reader declares | No per-record version; unknown record and event kinds refuse by name | Snapshot and retention floor (DL-428) |
| Archive | `runner_archive` → archive readers and writer | `meta.layout = "dsl41-archive-content-2"` | Each table and view's schema | Foreign or missing layout refuses writing and pruning waits. Layout 1 steps to layout 2 when the archive opens (§4; DL-545, DL-601). | Retained archive |
| FW evidence | `FileWatcherAdapter` → `read_watch_log` | `artifact_format_version = 1` on every `watch.jsonl` line; `kind` is `start`, scalar `poll` or wildcard `sample` (DL-461) | Ignored | Unsupported or absent version, or unknown kind, refuses | Retained spool |
| Wrapper-owned spool files | Wrapper → adapter and startup (`spool_version_supported`) | `version = 1` on `spawn.json`, `status.json` | Ignored | Unsupported refuses; absent passes (DL-227) | Retained attempt directory |
| Wrapper input spec | Adapter → wrapper | `version = 2`, the first line of the wrapper's stdin | Refused by contract (§2 of wrapper protocol) | Version 1 refuses by name as retired (DL-575); other unsupported and absent versions refuse as unknown; both exit 2 at the wrapper | One launch |
| Perimeter journal | Access perimeter → audit; sequence recovery reads `access_seq` | `rec`; no version | Ignored | Not applicable; no engine decision dispatches it (DL-147) | Retained root |
| Access role map | Operator → `runner_access` loader | `format_version` | Refused | Unsupported or absent refuses | Operator's retained map |
| Stored configurations | Startup/update → `Configuration.from_bytes` | `configuration_format_version`, 1, 2 or 3 | Refused for all three | Unsupported refuses; absent selects supported version 1 (DL-437, DL-438) | Retained `configs` rows |
| IR-F catalogs | Lowering → `Configuration.from_bytes`, the reread worker, `ir.load_catalog` | `ir_version = "0.4"` | Ignored | 0.1, 0.2 and 0.3 refuse by name as retired; any other value, and an absent one, refuses as unknown. No dual-read for the step from 0.3 to 0.4 only: drain and fresh root, the owner's ruling for now (DL-561) | Retained `configs` rows; one reread request |
| Reload plans | update preparation → `read_plan` and update | `plan_format_version = 2`; `artifact_format_version` (PR-08d) | Ignored | Version 1 and an absent plan version refuse as retired (DL-486); other unsupported versions refuse; malformed plans return no plan. Unsupported artifact version makes `read_plan` return no plan; absent artifact version passes | Retained plan; an interrupted update requires it |
| Main-config input mapping | `main_config.prepare` → `from_parts` | `format_version = 1` in `main-inputs.json` | Ignored | Unsupported or absent refuses (DL-437) | Retained plan or stored capture |
| Main config | Site → `load_config` | `format_version = 1` | Refused; a restart refuses unknown names in `[engine]` only (DL-556) | Unsupported or absent refuses (DL-437) | Site's config file |
| Control socket | Client → `ControlServer` | Integer `v = 5` on every request (DL-498) | Ignored except strict `as` wrappers and reread/update envelopes | v1 to v4 refuse by name with their retiring entries; other unsupported or absent values refuse as unknown. Connection stays open; every bundled writer stamps 5, no fallback | One request; `subscribe` lasts to hangup |

A durable format can retire only when no retained instance needs its reader
(§3). Wire retirement needs the door to refuse the old dialect. SQLite
schema and engine state are distinct gates: a schema-compatible store can
still carry state this executable cannot interpret. One executable handles
one engine state version (DL-424). Drain with the old binary and start a
fresh root when changing state version, except for the conversion at start
in §4 (DL-601).

The step of the IR-F version from 0.3 to 0.4 follows the same rule (DL-561). It is the
owner's ruling for now, and it may change; any later IR-F version enters and leaves by the
four steps of §2. This build reads IR-F 0.4 only. A stored configuration at 0.3 is refused at
start by name, before any write, with the remedy: drain the root on the build that wrote it,
then start this build on a fresh root. Every reader of the root refuses the same way, as each
refuses a foreign state version. The step keeps the state version, the journal, the snapshot
and the configuration format; the catalog hash covers `ir_version`, so every catalog hashes
differently at 0.4.

State 30 stores job-owned schedule boundaries, pending occurrence identities and
halts. The snapshot carries the schedule floor. Its position holds `last_at`.
The journal records trusted RESUME inputs, scheduled tick identity and the
qualified dispositions of schedule faults and releases (DL-591, DL-592).
DL-596 adds the `start` fault site within state 30. Readers retain the original
meaning and positions of earlier fault receipts. An earlier state-30 reader
that encounters a `start` receipt refuses it. A failed start application records
its selected verdict in `site.apply_verdict` (DL-597).
A `decision` receipt identifies a job decision within any admitted input
(DL-598). Its decision ordinal counts evaluated starts, readmissions and
member window checks. Healthy decisions take no position in the existing
calendar receipt sequence. A consumed decision fault takes one position.
Replay checks the ordinal, position, job, decision kind, context and instant.
A job without a schedule can carry a halt alone in its snapshot, including
when the run has no schedule floor. Earlier state-30 readers refuse a
`decision` receipt or a snapshot containing that halt.
A hold release has one input event kind, `OFF_HOLD`, in the journal, the
stream and the request fingerprint, and replay applies DL-599's start rule to it.
A state-30 journal from an earlier development build that holds an `OFF_HOLD`
which started an idle manual job is not supported. Snapshots carry the resulting
job rows in the existing format. The conversion at start in §4 targets state 30
(DL-601).
Replay of an applied clear of a queued job asks for the same queue scan as the
live input (DL-600). A state-30 journal from an earlier development build that
holds such a clear is not supported. The record kinds and versions stay the same.
The authorizing admission records each first oracle stop against its open attempt
(DL-593). The same attempt ledger supplies the job's stop eligibility during
an update stop and while a terminal interpretation is owed. Snapshots carry
the active `stop_waiting` projection with the job revision. The optional
`stop_owner_hash` binds the open first-stop identities, causes and terminal
ordering stamps. Startup
checks the projection against the retained open work. An outcome and its only
follow-up plan commit together.
An ordinary terminal input with first-stop ownership carries its
`terminal_step` identity. Replay checks it against the plan and the done
mark. The job revision reflects the remaining owners when that input commits.
When a recovered spool result first creates a terminal plan, the plan records
its effective feed instant. The retained instant bounds the ordinary time half
before that feed. An admitted input may carry a later journal timestamp and
still uses the plan's original bound for deadline precedence (DL-593).
An unpaid replacement releases the job's stop protection and the job revision
moves even when the logical status is unchanged. The retained no-op decision
carries its first-stop receipt for exact retry. State 30 keeps the outcome and
follow-up record kinds of DL-576 and the
dispatch invocation data of DL-447. A foreign active state refuses at startup
and replay. Dispatches retain S, the logical run's
first committed dispatch sequence, their explicit environment overlay,
referenced inherited values, dispatch cwd and absolute stream paths.
Snapshots retain each job's latest dispatch even after completion or
journal pruning. Their required `dispatch_hash` binds the retained dispatches
and each open attempt's original dispatch. Replay never re-expands these paths.
Stored `RuntimeProfile` includes `job_env`, applied through configuration
revisions. Wrapper input is version 2 (DL-575); the adapter sends resolved
paths in its fields. Control `status` reads these stored
paths and returns null before dispatch, within dialect 5 (DL-498).
An empty `job_env` is omitted from canonical profiles and hashes (DL-447).
Dispatches and snapshots require valid invocation data and S.
Missing or damaged data refuses before recovery effects; S is never inferred.
The catalog's environment view depends on authenticated authority:
READ receives names only and no inherited names; OPS/ADM keep the full
view. Engine-owned `reread` uses live engine state (DL-463).

Control `status` may carry `clock_hold: {"wall", "until"}` while real wall
time is below engine time (DL-493). Clients may ignore this additive field
in dialect 5. It changes no record or state version.

Control `status` carries `engine_now`, the engine's present time, and
`history`, the history its start began in the transition rows or null (DL-541).
Clients may ignore these additive fields in dialect 5. They change no record or
state version. A terminal UI of this build reads its history from
`transitions` and sends no `trace`; against an engine without `engine_now` it
marks the alarm part of Problems unavailable.

Control `explain` adds `as_of`, `wake`, `attempt`, `disposition`,
`gates` and, when they apply, `capacity`, `dispatch`, `recovering` and
`watching`, plus seven identity fields per atom; `deps` adds
`upstream_atoms` (DL-534). These are additive fields in dialect 5. A start or decision
halt can also return null for `satisfied` when the condition was not evaluated
(DL-598). The control and state versions stay the same.

`root_id` is mandatory store identity, not a format version (DL-433).
Startup refuses a store without it. Clock domain is also checked separately.
A new binary version alone does not change the catalog or runtime hashes.

The site status hook receives one JSON object per event, with `v = 1` and every
key present, null where it does not apply (DL-446, DL-469). A hook must ignore
unknown fields and unknown events; an incompatible change increments `v`. The
engine keeps no copy of a payload and never reads one.

### Notes on the rows

**FW evidence (DL-461).** One reader accepts scalar and sampled observations.
The permitted sequence is one `start`, zero or more `poll` lines, then zero or
more `sample` lines. Samples carry `files`: each entry has a nonempty plain `path`
string and integer `device`, `inode`, `size`, `mtime_ns` and `ctime_ns` fields.
Device, inode and size are nonnegative. Timestamps use canonical datetime encoding.
A wildcard watch may retain a scalar prefix and append samples. The prefix keeps
its poll count and deadline but contributes no pathname stability.
A scalar line after a sample refuses. An attempt with sampled evidence keeps sampling for
the rest of that attempt; an exact target is matched as a literal path, `[` included
(DL-467). A watch an update changed is replaced by a new attempt of its run whose log is
`runs/<job>.<run>/<n>/watch.jsonl` (DL-566). The reader and its tolerance are unchanged.
An earlier build is not guarded on a root where a run of a file watch has a second attempt,
open or owed: the state version is the same and gives no refusal. Observed with the build
before DL-566: it can stop on such a root (an owed replacement, or the watch's next edit,
meets attempt one's log under another id), and it can report SUCCESS from evidence of an
earlier definition, the defect DL-566 closes. Go back to an earlier build only when no run
of a file watch is open. Existing records are never rewritten.
Scalar evidence is readable and not retired. Older binaries refuse `sample`
by kind and quarantine that evidence on startup; rollback cannot continue such a watch.
Shared artifact canonicalization, journal, snapshot and state versions are unchanged.

**Transition rows (DL-536).** The store adds `transitions`,
`transitions_coverage` and `transitions_history` where they are missing, at
its first writable open; `meta.schema_version` stays 1 and the state
version is unchanged. An older build of schema 1 opens such a store, ignores
the three tables and appends and prunes as before. The next start of this
build settles them with the journal (runner-design §7): it drops the rows
an older prune left and records the older build's appends as a gap. The `transitions`
query is additive within dialect 5; `trace` and `subscribe` are unchanged.

**History index (DL-539).** The store adds `job_runs`, `job_records` and
`history_coverage` where they are missing, at its first writable open;
`meta.schema_version` stays 1 and the state version is unchanged. An older
build of schema 1, with or without the transition rows, opens such a store,
ignores the three tables and appends and prunes as before. The next start
of this build settles them with the journal (runner-design §7): it drops
the rows an older prune left and records the older build's appends as a
gap. The `status` field `history_unavailable` is additive within dialect 5.

**Archive (DL-545, DL-601).** The archive is a separate file with its own layout.
This build creates an archive where the path is absent or the file is empty.
An archive with a foreign or missing layout stops archive writing and pruning
waits. The reading views are part of the layout. For a converted root,
`archive_cutovers` holds one row: the source state 29, the target state 30
and the last seq state 29 wrote. The `record_state` view gives state 29 for
the root's records at or below that seq and state 30 above it. The worker
stops and names the root when it is about to record the root's cut and the
archive already holds a record of the root above it, or when the root's
recorded cut differs from the live store's. It then writes no cut row and no
batch data; the layout step of the open may already be committed. Records
above a recorded, matching cut are ordinary. The live store's `schema_version` stays 1. The `status`
field `archive` remains additive within dialect 5.
The settings `archive_days` and `archive_path` are written to `engine.toml`
only when set. A build that predates the settings refuses them. Pruning with
archive copying disabled leaves gaps. Within one compatible layout, a restored live-store line is
recorded alongside the other lines the archive holds. A restore across the
cut from state 29 restores the root and its archive from one copy. Engines
that share one archive file are restored together (§4).

**Past runs (DL-540).** The `history` query is additive within dialect 5. It reads
the history index and writes nothing. Its one new code, `history_unavailable`, is
additive within dialect 5 too. The
store, the records, the snapshot and the state version are unchanged.

The `history` answer's attempt `dropped` (DL-582) is an additive field in
dialect 5. It reads the `dropped` key an outcome record holds when the spool
reader dropped a wrapper time field. When the end time was dropped, the
durable `follow_up` feed step of that outcome's plan and a recovered STATUS
input that carries the substituted end hold the key too; a dropped start
time alone is named in the outcome and the attempt history only. These keys
are additive and written only then; other records and the state version are
unchanged.

**Store and wire are different formats (DL-428).** Store kinds are
`input`, `decision`, `dispatch`, `dispatch_pending`, `outcome`, `follow_up`,
`drop`, `preflight`, `config` and `engine`. The stream projects `segment`
from an applied configuration and `advance` from a verbless input. It projects
`job_stop` from existing update intent and follow-up records when they establish
or release first-stop protection (DL-593).
[Control protocol §5](control-protocol.md#5-streaming-verb-subscribe) defines the stream;
its admission `seq` is not the SQLite row sequence. `check_record` refuses
unknown store kinds, engine/config events, outcome kinds and plan kinds.
The input event alphabet is strict too (DL-158).

The `config intent` reader ignores unknown fields. Every intent this build writes
carries `restart_boxes: []`; a missing key reads the same. A present value that
names box roots, a sorted list of unique names, is retired: record and snapshot
readers refuse it by name, citing DL-562, and a restart refuses it before any
write or signal. Any other present value is refused as malformed (DL-489). Either
refusal also stops history, replay and subscribe backfill, and a snapshot refusal
names the store path and snapshot sequence. Snapshots carry the intent body
unchanged. State version stays 28: no reader derives state from the key. The field
alone is compatible: a build from DL-559 on reads `[]` as no root. The root as a
whole is not: a build before DL-561 needs IR-F 0.3 and refuses this build's
catalog. A state-28 build that does not know the key ignores it and recomputes the
roots, so let an open update finish (`status.update` absent) before rollback or
takeover by a standby on the older package (DL-489).

**Membership refusal (DL-559).** The `update` refusal code `tree_active` and the `reread`
field `preview.update_refusal` are additive within dialect 5. A refusal writes nothing, so
the store, the records, the snapshot and the state version are unchanged. A client that
does not know the field ignores it; one that does not know the code prints it as any
refusal.

**Owed attempts (DL-564).** The `config applied` record adds an optional `woken` list: the
sorted names of the members the application owes one attempt. The wire's `segment` carries
the same `woken` only when it is not empty, an addition within dialect 5. The snapshot's
oracle rows add an optional `woken` map from name to cause, written only while an attempt is
owed. A reader takes an absent key as empty, and a replay reads the names from the segment
alone. An earlier build ignores the record's key and refuses a snapshot that carries the
snapshot's key. The state version stays 28 and no format version moves, by the exception
`runner_ledger` states.

Two things are guaranteed. This build replays every log of an earlier build that it reads
(an IR-F 0.4 root, DL-561) to that build's state, since an absent `woken` owes nothing. An
earlier build started on a drained stop's final snapshot either holds this build's state or
refuses the snapshot: the snapshot carries the key while a debt is owed, from the
application to the next input. The application's own step feeds that input; after a death
between the two, the debt waits for the next input this build feeds.

Not guarded: an earlier build that replays this build's log past an application with `woken`.
It ignores the key. It may refuse the store, or go on with other state: an attempt not made,
another `started_by` or run number. This build may then refuse the store that build went on
with: at a restart until a snapshot lies past the difference, and in the offline readers
(`runs`, history) longer, at the latest until retention prunes past the segment, since
`replay_store` reads a snapshot only once the oldest records are pruned. So go back to an earlier build only from a
drained stop; its offline history of a store that holds such an attempt can still refuse.

**Seeded globals (DL-579).** The `config applied` record adds an optional `seeded` list, the
sorted names of the globals the application sets, written only when it is not empty. The
wire's `segment` carries the same list on the same terms, an addition within dialect 5. The
snapshot's oracle rows add an optional `seeded` map from name to its declared value and the
integer configuration revision that declared it, written only while a seed is owed. The guarantees, the exception `runner_ledger` states and the
unguarded case are those of the owed attempts above, with a global not set, its revision and
its readers' attempts in place of the attempt. The state version stays 29.

**SEND_SIGNAL and `engine.job_exec` (DL-586).** The `sendevent` verb SEND_SIGNAL, its
payload field `signals` and the refusal codes `not_a_command`, `job_not_running`,
`stop_in_progress` and `not_exec_composed` are additions within dialect 5; an earlier engine
answers the verb with `unknown_verb`. The event alphabet grows by one kind under the rule
above: an admitted SEND_SIGNAL is an `input` record of that kind, and this build replays it
as a no-op that writes nothing. An earlier build refuses a store whose replay meets one, by
the kind's name. The record adds no field to any other record, and no state derives from it,
so the state version stays 29. The setting `job_exec` is a runtime-policy field. A profile
omits it while it is false, so every stored configuration, runtime hash and definition hash
of an estate that leaves it off is unchanged; definition hashes leave it out in any case. An
earlier build refuses a stored configuration that holds it, as it refuses any field it does
not know, and refuses a main config that names it under `[engine]`. The wrapper protocol is
unchanged: its `signal` line exists since DL-575.

**Main-config captures and plans (DL-437, DL-438).** New configuration rows use version 3.
A required `job_order` list names every catalog job exactly once. The catalog
map is canonical and sorted; readers rebuild it in `job_order` order
before scheduling or replay. `source_capture` is optional in version 3.
Versions 1 and 2 are readable. Version 2 requires captured sources; an
absent discriminator selects version 1. A version-2 reader recompiles only
the stored capture, checks that its catalog hash matches the stored catalog,
and restores that capture's job order. An unreadable or mismatched capture
refuses the row. A version-1 row has no capture and is read in sorted job
order. No stored row is rewritten. All three versions reject
unknown top-level fields. The configuration digest covers the format version
and job order; `catalog_hash` is order-free.

An interrupted update keeps an equal decoded row already at its expected
revision, including one written by a version-1 or version-2 writer before
`config applied`. A different row or an unexpected revision refuses before
any write. Otherwise an admitted update appends exactly the next revision (DL-438).
An equal candidate completes before admission, removes its prepared plan directory
when it can, and writes no revision or record (DL-478). Its successful answer adds the optional
`unchanged: {rev, catalog_hash}` field; wire dialects and persisted formats stay unchanged.

OPS reread and tokenless update use dialect 5 (DL-463, DL-498, DL-567).
Status may carry an optional memory-only reread annotation.
The staged read adds, within dialect 5, the optional request field `read` on `reread` and
`update`, `staged_read` on the `reread` and `status` answers, and `stale_plan` for a name
that is not the staged read. The absence of `read` selects the files on disk: an `update`
without it reads the files and applies them, as a client of 2.1.0 means it. A staged read's
name is the first 12 hex digits of its plan token; `status`'s `update.token` shows a
stopping update's whole token. The staged read is in memory only; no record, plan or state
format changes (DL-569).
Persisted formats are independent of the control dialect.
Older engines refuse without client fallback.

Main-config plans use version 2. Version 1 and an absent version refuse as
retired, citing DL-486, including interrupted-update recovery before writes or signals.
`plan.json` carries `seed_only`, a list of `{name, old_hash, new_hash}`, present
even when empty. An absent key means the plan was classified with seed-only edits as
changed, and recovery recomputes the difference that way. A build that does not know
the key reads such a job as changed and refuses to resume the plan, so let an open
update finish before going back. The `config applied` record adds an optional
`seed_only` list of `[job, before, after]` for display; a reader takes an absent key
as empty. Plan, journal and state versions stay unchanged (DL-533).
A client that predates `preview.seed_only` ignores it: it leaves the seed-only jobs
out of every count (with one such job among 300 it prints `unchanged 299`) and can
print "estate files changed, but no job or setting did", while its exit codes and
the update itself stay right.
`main-inputs.json` binds
config bytes, environment, lint policy, source mapping, membership and part
names. Each Python part retains its generated JIL. Every part has a SHA-256
in `plan.json`, published last. Update preparation reads, in an isolated worker, the captured
bytes of the staged read a request names in `read`, or current sources when the request has
no `read` field (DL-463, DL-569); application validates
the internal artifact and executes its captured generated JIL.
Stored configuration rows retain the capture for replay and restart.

The main config selects one engine through `/etc/dsl41/dsl41.toml` or an
absolute `--config`. Paths anchor at that file. Ordinary globs expand in
sorted order; `**`, unreadable inputs, duplicate selections and duplicate
jobs refuse. JIL and `estate()` inputs compile together. `lint.refuse` is
`none` (default), `error` or `warn`; it considers unignored findings.
Input, lowering and preflight errors are hard errors. A rehearsal root
must neither equal nor contain the engine root, nor lie inside it.

Main-config restart restores the last applied revision. Estate, lint and
`engine.environment` edits stay pending. Disk host identity,
`machine_policy`, the access map, the status hook settings (`status_hook`,
`status_hook_long_running_s`; DL-446), `expired_dir` (DL-557) and the current `kill_signals` apply at launch;
invalid values exit 2 (DL-462). The kill list changes later kills, not replay
or ordinary leftover cleanup. It is excluded from job-definition hashes, as are
`job_env` (DL-447) and `fw_default_interval_s` (DL-469).
Stored configuration and plan formats do not change.
A missing interrupted-update plan refuses before writes or signals.
With the same state and format versions, restart restores the applied v3 IR,
profile and job order without recompiling captures (DL-468). Missing settings
take current defaults, which must preserve the earlier behavior. The one
exception is `expired_dir`: unset, the engine removes the run root's expired
files, which an earlier build kept (DL-557). Captured config and launch
metadata are compared through the current models, without rewriting retained
bytes. A scanner refusal only makes `spec` source views unavailable.
An interrupted update still compiles its captured candidate; a candidate the
new binary rejects, or whose job diff differs from the recorded plan, refuses
restart before writes or signals (DL-468). Compiler version metadata alone does
not invalidate an otherwise matching retained configuration row. Missing runtime-policy
keys are omitted from recomputed definition hashes only at their earlier-behavior
defaults. Drift refuses for a job already listed as changed. Placement and
runtime-variable checks apply (DL-437, DL-447).
A restart refuses an unknown `[engine]` key by name (DL-556). It offers no
legacy-root conversion, and the pending scan blocks the loop. These are limits.

**Wrapper evidence and input.** Spool readers ignore unknown fields but
reject a present version other than the integer 1; booleans and floats do
not count (DL-151). Only the two wrapper spool files allow an absent
`version` (DL-157, DL-227). Stored configurations support an absent discriminator
as version 1 (DL-437).
Reload plans refuse an absent discriminator as retired version 1 (DL-486).
Unread or mismatched restart evidence is quarantined under DL-433 unless
the status reads;
missing evidence follows the interruption rule, not a guessed outcome.

The wrapper input schema is frozen (DL-150). Optional `shell` and `limits`
fields extend it (DL-492). Their absence selects `/bin/sh` and no
child limits. Unknown fields refuse. Its field/type restrictions
are in [wrapper protocol §2](wrapper-protocol.md#2-wrapper-input-spec-frozen).
The adapter launches the wrapper by file path; the input is the first line
of the wrapper's stdin, and the same pipe stays open as the lifeline. The
wrapper moves it off descriptor 0 and points 0 at `/dev/null`. A refused
spec writes no spawn record. A spec-version change requires coordinating
the adapter and wrapper. Version 2 left version 1's `lifeline_fd`; the
adapter and the wrapper ship together and an upgrade stops every wrapper
first, so the step took §2's four steps in one release, as a wire row may,
and no reader of version 1 is kept (DL-575).

**Socket additions.** `as` is a one-request wrapper in dialect 5 (DL-499).
An older engine refuses the unknown command; no client falls back to a plain
request. The wrapper changes no inner envelope or durable format.
Unknown answer fields are ignored. An added field
that leaves reply classification unchanged needs no new dialect (DL-217).
A field that changes classification needs a new dialect. Version is per
request, not per connection: a refusal ends one request, then the next line
is read normally. `subscribe` owns its connection until hangup.

**Excluded artifact families.** DL-424 excludes closed estate artifacts,
supervisor receipts, maintenance records, leases and the supervisor socket.
DL-424's RETIRED list is the pointer for supervisor-protocol §§2, 3 and 5,
period-model §§1.1, 2, 3.2, 3.5 and 12a, and deployment-runbook §2a.
DL-401 defines the excluded maintenance-record dialect. These are
decision-log pointers, not required recovery inputs.

## 2. Entering service

A new dialect enters in four steps, in this order.

1. **Introduce.** The version is defined, and its readers gain
   **dual-read**: they accept both the current dialect and the new one.
   Nothing writes the new one yet.
2. **Dual-read overlap, with positive compatibility tests.** Both versions
   are read, and each round-trip is pinned. The tests are positive: they
   assert that the old dialect is still read correctly, not only that the
   new one is. A suite of negative tests alone still passes an
   implementation that has dropped the old reader.
3. **Writer switch.** The writer emits the new dialect. **New instances
   only**: nothing rewrites an existing instance.
4. **Retire.** The old dialect leaves under §3's gate. That is usually much
   later, and sometimes never.

Steps 1 to 3 may land in one release. **On a durable row, step 4 may not
join them** (DL-150). At step 3 every old instance still exists, so the
retirement gate cannot be met.

**On a wire row it may.** Nothing durable holds a wire dialect, so the gate
is met by construction (§3). The only remaining question is whether any
client still sends the old version. That is a deployment question, not a
retention one. It can be answered in one release when the clients ship with
the server. It cannot be answered when they do not, so the four steps stay
the default for wire rows too.

The reset clause (§5), the conversion at start (§4) and the drain and
fresh-root rule (§1) each apply within their stated scope. The drain and fresh-root rule applies
only to the engine state version (DL-424) and to the one step of the IR-F
version from 0.3 to 0.4 (DL-561). That step is the owner's ruling for now;
any later IR-F version follows the four steps above. Under the rule, a root
written by the earlier build is never this build's root: the earlier build
drains it, and this build starts on a fresh one. That root's instances are
therefore outside the set this build retains (§3), and the refusal by name
is the tombstone that meets the root if this build is started on it (§6).

## 3. Retiring

**The gate is actual absence, not eligibility.**

> A dialect may be retired when **no instance of it exists** — not when every
> instance has become eligible for deletion.

A socket row meets the gate **by construction**. Nothing durable carries a
wire dialect. An instance is one request, gone once it is answered, or one
`subscribe` stream, gone at hangup. There is no instance to be absent, so
retirement needs only the door refusing the version.

For a durable row, the gate means every instance is gone from every root
or file the operator keeps. Held evidence is present. Prunable but present
evidence is present too; eligibility to delete is not deletion (DL-150).

**"Exists" is scoped to what the operator keeps** (DL-150). A copy that has
left the retained set is not an instance this gate can see: an archive tape,
a colleague's laptop, a root restored from a backup years later. Waiting for
such copies would mean never retiring anything. §6 covers them: the gate
covers the retained set, and the tombstone covers everything else.

**Under the drain and fresh-root rule (§1), a root belongs to the build that
wrote it.** A root the earlier build drains is kept for that build, not for
this one, so its instances do not hold this build's gate. This applies only
to the engine state version (DL-424) and to the IR-F step from 0.3 to 0.4,
the owner's ruling for now (DL-561); a later IR-F version keeps §2's
lifecycle and this gate.

Retirement is implemented as **refusal by name**, never by deleting the
reader alone. §6 says how.

## 4. Migration is not this contract's mechanism

Dual-read and retirement do not transform instances. A transformation
needs a decision-log entry and verification proof. Preserve immutable
digest-bound source evidence. The IR-F step from
0.3 to 0.4 uses the drain and fresh-root rule (DL-561). A later IR-F
version change follows §2.

A release converts the root of the state before it at its own start
(DL-601). This build converts a state-29 root to state 30. The build that
wrote the root must have stopped it cleanly. The store's last two records are
the `clean_shutdown` record and the snapshot marker after it. The snapshot's
configuration is current, no update is open, and every open attempt belongs
to a file-watch job. The snapshot reads as a state-29 snapshot.

The start checks this on a private copy of the store, converts the copy, and
runs every start check on the converted copy. A refusal names the failed
item, leaves the root unchanged and names the remedy (DL-433). The
conversion is the start's first write: one SQLite transaction. It first
checks that the real last snapshot row holds the bytes the copy was converted
from.

The conversion reads the last snapshot, the `clean_shutdown` record at its
seq and the snapshot marker after it. It never replays an input that state
29 wrote (DL-424). It rewrites the last snapshot row and its document to
state 30. Each job of the snapshot's configuration gets a schedule boundary
at the old frontier. The boundary excludes the frontier when the old ticks
list the job there, and includes it otherwise. The job has no pending
occurrence and no halt. The schedule floor is empty, and the old frontier
and ticks are dropped.

The conversion sets `meta.state_version` to 30, `meta.cutover_seq` to the
snapshot marker's seq and `meta.cutover_state` to 29. It deletes no row. The
rows at or below `meta.cutover_seq` stay as history and are never replayed.
A restart anchors at the latest snapshot. The offline readers, `dsl41 runs`
and `dsl41 journal`, anchor at the latest snapshot when `meta.cutover_seq`
is set, as they do for a pruned store.

The archive steps from layout 1 to layout 2 when it opens. When the live
store names a cut and the archive has no cut row for the root, the archive
worker inserts one in a batch's transaction. The archive note in §1 gives the
row and the worker's stop. Only the archive worker writes the archive
(DL-545).

The [operator procedure](deploy.md#upgrade-the-engine) is stop, install,
start. A state-30 root that an earlier development build converted is not
supported. Other engine state changes use the drain and fresh-root rule in §1
(DL-424).

## 5. The reset clause

> While **nothing runs in production**, a decision-log entry may declare a
> **pre-production reset**: a dialect is retired without §2's lifecycle, and
> every artifact written before the reset becomes unreadable.

The clause skips the lifecycle, not the §3 gate (DL-150).

The clause is sound only under its condition. With no estate anywhere, the
§3 gate is met trivially: there is no instance to be absent. §2's lifecycle
then has nothing to protect. §2 keeps an old reader working while old
instances are still met; with none, its four steps protect nobody and reduce
to the last one.

**"Nothing runs in production" is the licence; actual absence is still what
the gate requires.** These are two separate claims, and the entry must
supply both. No production estate makes it credible that no instance was
ever written. It does not by itself prove it. An entry that shows only the
first has shown that no estate would notice, not that there is nothing to
find.

DL-138 supplies the retirement ruling for the dialects listed in §8.

A reset makes pre-reset roots unreadable. That is its cost, and the entry
that takes it states it.

## 6. Tombstone registries

A retired dialect gets a **tombstone**, not a deleted reader. The difference
is what the operator sees. A tombstone names the dialect and the
decision-log entry that retired it. A deleted reader produces a generic
parse error, or silence.

The rules:

- **Owner-local.** The registry lives with the reader that owns the
  question. There is no central table of retired things. A central table
  must be consulted by readers that have no other reason to know about it,
  and it drifts from the readers that do.
- **Append-only.** A dialect is added when it is retired. A row is never
  removed and never reused, because a root written before the retirement can
  still arrive on an operator's disk.
- **Refusal by name, with the decision-log citation.** The message names the
  dialect and the entry. "Unknown record kind" is not a tombstone.
- **A tombstone is not the unknown case.** A value that is neither current
  nor in the registry is refused too, but as an unknown, with its own
  distinct error. Merging the two loses the difference between "this used to
  be legal" and "this was never legal", which is the difference between an
  old root and a corrupt one.

A **registry** is the form a tombstone takes when the discriminator has many
values (DL-150): a table beside the reader, one row per retired value. When
the discriminator has two values, such as a boolean field whose one legal
value is `false`, the refusal lives in that field's validator and no
table is built. A table with one row is a table nobody consults. The four
rules above still apply: the message names the value and its entry, and the
malformed case keeps its own distinct error.

The control-version registry lives beside the shared refusal function in
`runner_admission.py`. It records v1 (DL-90), v2 (DL-118), and v3 and v4
(DL-498). Both socket and envelope doors use that function. Only integer
versions select a tombstone; strings, booleans and absent values remain unknown.
Both cases use `unsupported_version` and leave the connection open.

The IR-F registry, `ir.RETIRED_IR_VERSIONS`, lives beside `ir.check_ir_version`,
which every IR-F reader calls before it validates the payload. It records 0.1
(DL-73), 0.2 (DL-253) and 0.3 (DL-561). A retired version is refused as
`IR-F version 0.3 is retired (DL-561)`; any other value, and an absent one, as
`unknown IR-F version`.

Wrapper input version 1 is retired (DL-575). The wrapper refuses it, before
it reads any other field, as `wrapper input spec version 1 is retired
(DL-575)`, and exits 2; any other version but 2 is `unsupported spec version`.

Reload plan version 1, including an absent `plan_format_version`, is retired
(DL-486). Its reader refuses with `reload plan version 1 is retired (DL-486)`.
An open update holding such a plan refuses restart before writes or signals.

A `config intent` whose `restart_boxes` names box roots is retired (DL-562). Its
reader, `runner_journal.check_restart_boxes`, refuses it as `config intent
restart_boxes [...]: an update that restarts a box is retired (DL-562); this build
restarts no box and completes no such update`; any other value but `[]` or an absent
key keeps its own malformed refusal (DL-489). Every reader of a stored snapshot
(`runner_journal.read_snapshot`) checks the IR-F version of the root's newest
configuration first, and every other reader loads a configuration before it reads
an intent, so a root an older build wrote meets DL-561's refusal and remedy, never
this one.

## 7. What every evolution event owes

One decision-log entry, plus **dispatcher tests on every affected row**:

1. the current dialect is accepted;
2. every retired dialect is refused **by name**, naming its retiring entry;
3. an unknown **field** follows the row's tolerance rule: ignored on a
   tolerant row, refused on a strict one;
4. an unsupported **version** is refused, on every affected row that has a
   version.

Cases 3 and 4 are tested separately. A single test with a message that has
both an unknown field and an unknown version proves neither.

The perimeter journal has no version and is exempt from case 4 by
construction: no engine dispatches it (DL-147, DL-150). A row may join
that exception only the same way: by an entry showing that nothing reads
the artifact for a decision. "We did not add one" is not a construction.

Store records meet case 4 through the store row's schema and state-version
tests (DL-428); they are not a case-4 exception.

## 8. The DL-138 retirement

DL-138 and DL-150 define the named refusals for `header`, `result`,
standalone `effect`, `legacy_batch: true`, catalog hash version 1,
the `manifest/` layout and the `adopting` anchor state.
DL-424 excludes the JSONL/period artifact families; DL-428 refuses legacy
roots with no SQLite store. These pointers preserve the dialect names;
they do not promise that the SQLite reader accepts a legacy root.

Citation pointers:

- DL-135 — retention eligibility is distinct from absence (§3, DL-150).
- E7 — interrupted attempts follow runner-design §7 (DL-424, DL-433).
- PR-08d — `canon.check_artifact_version` gates watch lines, reload plans and store payloads; see §1.
