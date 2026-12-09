# Control protocol — the engine's public contract

For architects tracing control requests, replies and retry guarantees.
The architect track under [Documents](../README.md#documents) supplies the wider design.
Deployment procedures are in [deploy.md](deploy.md).

Status: frozen at **v5** (DL-498). Entries that rule parts of it include
DL-133, DL-135, DL-146, DL-147, DL-148, DL-150, DL-151, DL-158, DL-172,
DL-189, DL-216, DL-217, DL-228, DL-233, DL-256, DL-264, DL-267, DL-272,
DL-274, DL-292, DL-295, DL-297 and DL-353. This document is normative for
the control plane of `docs/runner-design.md` §10. A change to a frozen item
requires a decision-log
entry. Each entry is cited where it applies.

The control socket speaks one dialect, v5 (DL-498). Every request names it.
Versions v1 (DL-90), v2 (DL-118), v3 and v4 (DL-498) are retired.
The version door in §2 refuses each by name with its retiring entry.
Other values, including an absent version, are refused as unknown.

OPS `reread` reads current inputs and stages the read. OPS `update` applies the staged read
it names, or reads and applies current inputs (DL-567, DL-569).
Status may carry a reread annotation and the staged read (DL-463, DL-569).
KILLJOB accepts optional `payload.kill_signals`, an ordered array of supported
positive integer signals ending in KILL (9). `sendevent -k 2,9` supplies it
for that command and its causal kills (DL-462).
A list holds at most 64 signals, so its `kill` line reaches the wrapper whole;
a longer one is refused `invalid_argument` (DL-576).
SEND_SIGNAL carries `payload.signals`, an ordered array of 1 to 64 supported
positive integer signals. It sends them to a running command's process and
changes no state (§3, DL-586).

Every bundled client stamps v5. The engine and every client change together.
A terminal UI started from an old build is refused by name and must be restarted.
An older engine's refusal is printed by the client, without fallback (DL-498).
Responses and subscription records use the shapes below.

The control protocol speaks in semantic terms (conditions, boxes,
statuses, sendevent verbs), which runner-design §11's scope fence assigns
to dsl41 permanently. The engine starts wrappers under
[wrapper-protocol.md](wrapper-protocol.md).

```text
operators / TUI / CLI ──[ this document ]──▶ engine ──[ wrapper-protocol.md ]──▶ wrappers
```

This shows the control and wrapper boundaries, not the command processes.
The supervisor tier and its protocol are retired (DL-424).

Implementation: `src/dsl41/runner_control.py` owns both ends: the server,
the wire vocabulary, and the three clients.

## 1. Roles

- **server** (`ControlServer`): one per run root, owned by the engine
  process. Mutating verbs inject into the engine's single-writer loop.
  Query verbs are pure projections; §4 says what that claims.
- **async client** (`ControlClient`): one persistent request/response
  connection, plus a separate connection for each `subscribe`. Drives the
  TUI of runner-design §11 (`dsl41 run --ui`, `dsl41 ui`, `dsl41 serve`).
  `ControlClient(path, person=None)` wraps requests and subscriptions in `as`
  when given a person (DL-499). It returns the inner answer unchanged.
- **sync client** (`roundtrip`): one-shot blocking request/response for
  callers outside an event loop. Drives `dsl41 sendevent`, `dsl41 query`
  and `dsl41 off-hold-all` (DL-423).
- **blocking subscription client** (`subscribe_lines`, DL-172): one
  connection held open for the life of a `subscribe`. It yields the ack
  and then store records, and drives `dsl41 query subscribe`. It lets a
  transport `OSError` propagate and raises `ControlClientError` for a
  protocol failure.

The async and sync clients raise `ControlClientError` on any transport or
decode failure. None of the three maps errors to exit codes; that is the
CLI's job.

## 2. Transport and framing (frozen)

- A **unix domain socket** at `<run_root>/control.sock`, mode `0600`. The
  mode is set by umask at bind and set again by chmod after, because some
  platforms ignore umask on bind. When an access map names a
  `socket_group`, the socket keeps its owner, takes that group, and is set
  to `0660`; the run root opens to `0710` traversal
  (`docs/access-model.md` §8, DL-146, DL-147). Estates without a
  configured map keep `0600` exactly.
- **JSON lines**, both directions. One request object per line; one
  response object per line. The stream buffer limit is `LINE_LIMIT`
  (16 MiB). One `status` response covers every job on a single line, and
  it overruns asyncio's 64 KiB default at roughly 300 jobs. A `subscribe`
  stream's record lines can be longer, up to the §5 budget
  (`4 × LINE_LIMIT`, 64 MiB), and a subscriber reads them at that limit.
  A line ends at its `\n` (DL-216). A request fragment that reaches EOF
  without one is dropped unanswered and never parsed: its client died
  mid-write, and a truncated command must not run.
- **A client that attempted a write cannot prove the request did not
  arrive** (DL-216). A write can fail after the peer took every byte, or
  some of them. So a client treats any failure from its first write
  attempt on as an unknown outcome (`delivered`), never as "not sent".
  Only a failure before any write, such as a refused connect, is
  undelivered.
- **The engine accepts only v5** (DL-498). Every request carries `v`,
  including queries and `subscribe`.
  The check runs before the request is routed. So `subscribe`, which owns
  its connection and never reaches the response path, is not an
  unversioned door. A refusal does not close the connection: the next
  line on it may be well-formed.
- The answer to a request is `{"ok": true, …}` or
  `{"ok": false, "code": "<code>", "error": "<message>"}` (DL-272).
  `code` is stable and names the reason. The code table below lists every
  code. `error` is human-readable prose and may change. The other lines a
  server writes, the §5 store records and the gap marker, carry no
  `ok`.
- Routed responses carry the **read header**: `baseline_id` and
  `applied_index` (DL-148, §4). `baseline_id` is the
  identity stored at engine-store creation. It survives engine restarts
  and configuration updates (DL-424, DL-428). `applied_index` is the
  engine's applied admission index, not a configuration revision or the
  SQLite journal seq. The header is stamped after routing
  (DL-148). A `transitions` answer names the `applied_index` its read
  saw, taken when the read began, and that one stands (DL-536). Headerless answers are the pre-routing malformed-line,
  version, credential, `as` wrapper and access refusals, the internal-error answer of
  a handler that raised, and every line `subscribe` writes (§5).
  DL-117's period identity and PR-03's lineage proof under DL-133 resolve to DL-424.
- A malformed line answers `{"ok": false, "code": "malformed_request",
  "error": "bad request: …"}`, and the stream stays in sync. That holds
  for invalid JSON **within** `LINE_LIMIT`. A line over the limit is a
  framing failure the reader cannot answer past. The connection closes
  with no answer, and the caller reads it as a transport error. A handler
  that raises answers `{"ok": false, "code": "internal_error", "error":
  "internal error: …"}` rather than leaving the request unanswered. A
  client must never see a bare timeout for a query bug. A statechart error
  is not a query bug: it gets no answer, the connection hangs up, and the
  engine stops with exit 7 (DL-353).
- **A failed engine writes nothing more** on any connection (DL-563): a
  store write raised, a statechart error was met, or an exception left its
  loop. A request it has not answered gets no answer: no line that §§3 to 5
  name, and no `internal_error` for a handler that raises. A stream gets no
  further line. Bytes written before the failure drain as at any shutdown (§5),
  and the connection closes at the teardown, as a killed engine's does. A
  client whose request had no answer already reads that close as a
  transport error, and after a write as an unknown outcome (above). An
  acknowledged subscription reads it as the end of its stream (§6).
- Consumers must ignore unknown fields (forward compatibility).

**Socket lifecycle.** On start the server probes an existing socket file
by connecting. A successful connect means a live engine already serves
this run root, and the second engine refuses. A refused connect means a
crashed run's leftover file, which is unlinked and claimed. The probe is
not the election, and neither is the bind: the bind replaces an existing
socket file rather than failing on it. The `leader.lock` flock is what
keeps two engines apart. It enforces one engine per run root
(DL-100 as narrowed by DL-424). The engine takes it before it
opens anything, so the probe runs after the lock is held. The probe
cleans up a stale socket file and is a second refusal door: it refuses
to start when a live engine answers it.

**The version handshake** is the per-request version door above (DL-90, DL-498).

**One-request person (`as`, DL-499).** After the outer version check, the gate
accepts `{"v":5,"cmd":"as","user":"alice","roles":["operators"],"request":{...}}`
only on an armed estate from the engine's effective uid.
Otherwise it answers `access_denied`, naming the missing access file or required
account and citing access-model §9. Outer keys must be exactly those shown.
`user` and each role must be non-blank scalar strings; `roles` is a list, possibly
empty. `request` must be an object. Its `v` is absent or the same integer as the
outer version; malformed wrappers answer `invalid_argument`.
All wrapper refusals carry `refused: true`, have no read header or receipt and
leave the connection open. The wrapper itself writes no receipt.
The inner request takes the outer version and the person's `app/<user>` principal.
Only it reaches access decisions, actor stamping and dispatch.
There is one unwrap; a nested `as` meets the ordinary closed command table.
The connection keeps its OS principal for the next plain request.
[Access §9](access-model.md#9-the-web-tier) owns authentication and role rules.

**Stopping the engine** is `{"cmd": "engine_stop", "v": 5}`, the
`dsl41 engine stop` verb, at the `adm` tier (`docs/access-model.md` §10).
It is a step of the engine's single writer, as SIGTERM is: every mutation
is admitted wholly before it, or after it and rejected with
`engine_draining`. `status`, the other queries, `subscribe` and
`engine_stop` stay legal while the engine drains. The answer is
`{"ok": true, "engine": "DRAINING"}`, or `"STOPPED"` when nothing was left
to settle. A second stop moves the drain's deadline to now. The engine
then records `clean_shutdown` or `unclean_shutdown` and exits 0; its
socket goes with it. A stop the loop does not take within the decision
window answers `decision_timeout`.
`dsl41 engine stop --wait` reads the engine's pid from the socket's peer credentials
and its start token from the process table, on the connection that carries the stop,
before its first write (`roundtrip`'s `peer`). It returns when that process is gone. Where the socket gives
no peer pid, or no connection is made, it waits on `leader.lock` (DL-496).

**Reread and update (DL-462, DL-463).**

The OPS request `{"v":5,"cmd":"reread","claimed_actor":null}` reports current
inputs from the main config the engine was last started with (DL-486).
Engines without a main config refuse reread and update (DL-463). It runs preparation
in an owned worker and admits no engine mutation; the plan of a read it stages is stored under
`plans/` (the staged read, below).
Runtime state never refuses a diff. Broken input returns `invalid_argument`
with the reason no diff is available; worker failures return `engine_error`.
Success adds `live_rev`, `source: {kind, path}` and `preview` to the read header.
Preview has added/changed/removed names, the seed-only jobs (`seed_only`: each
`{name, before, after}`, a kept job whose `status:` line alone changed; DL-533),
the unchanged count without them, stops, restored flags,
the stops marked non-idempotent with their reasons (`non_idempotent`; DL-463, DL-482),
source changes, diagnostics, lint findings and per-job effects (`rerun`, `hold`
or `remove`). An update restarts no box, so every effect is a stop's (DL-559).
Effects use the first matching rule: `hold` for a marked stop the plan keeps,
neither removed nor retyped, and for a kept file watch whose open attempt of its
current run is at the attempt limit (DL-485, DL-566); `remove` for a stop the
candidate removes or retypes; `rerun` for any other stop.

`preview.update_refusal` is the update's own refusal forecast for the state
reread read (DL-559): `null`, or `{"code": "tree_active", "names": [...]}` when
the update would be refused, with the names the refusal would give. One pure
function computes it at the forecast and at the admission, from the two catalogs,
the rows' statuses, the jobs the engine owns a process of and the stop set; the
engine's snapshot for the preparation carries the owned names. It follows the
order the update refuses in: it is `null` when the update's preparation would
refuse first (the shared candidate check behind `blocked`). Reread still
succeeds and still shows the whole diff. It is an additive field; a client may
ignore it, and no version step is needed (DL-217).
Readiness findings accompany a valid diff.
The optional `preview.definition_changes` holds `groups`, `blocked`,
`sources_changed`, `settings_changed` and `omitted` (DL-482).
A group has `field`, `scope` (`job`, `refs` or `settings`), bounded display
strings `before` and `after`, `complex`, `redacted`, and sorted `jobs`.
Labels omit JobIR sub-model containers, identified through `model_fields`,
and trailing `cond`. Changed references name the entity and field. References
that only appear or disappear beside a direct job-field edit are omitted.
Settings occur once with an empty job list. `job_env` exposes variable names
only; its values are absent from this display field. Values over 120 characters
end in `[cut]`. The whole field has a 1 MiB serialized byte budget, including
reserved space for engine-state advice; `omitted` counts further differences
not shown. Update preparation omits this field.
`blocked` gives reasons from the shared candidate check plus draining or open
update state observed when reread finishes. Existing diagnostic findings are
counted rather than copied. This is a passive forecast, not an admission.
`sources_changed` compares candidate input fingerprints with applied inputs,
or is null when unavailable; it does not establish configuration equality.
A client may ignore the field; no version step is needed (DL-217).

The optional `preview.lint_summary` contains the policy line, findings grouped
from their objects, then the host-launch and preflight lines (DL-483).
Errors and policy-blocked findings print in full. Other warnings and infos
are counted by code and severity, followed by the full-list command when
anything is counted. `lint_messages` keeps every finding in full.
Reread clients print `lint_summary` when present, otherwise `lint_messages`
verbatim. Update preparation omits `lint_summary`. No version step is needed
(DL-217).

The OPS update request (DL-567) is `{"v":5,"cmd":"update","baseline_id":"...",
"request_id":"...","claimed_actor":null,"wait":false,"retry_only":false}`.
Only the listed fields and the optional `read` (below) are accepted. No token, source path,
consent or `expect` is accepted. Without `read` the engine prepares current inputs itself and
checks the captured revision before effects.

**The staged read (DL-569).** The engine keeps at most one staged read, in memory; a restart
forgets it. A `reread` of the files stages its read when the candidate passes the preparation
checks behind `blocked`, is not wholly the applied configuration (the equality of DL-478), the
revision it read is still the applied one when it finishes, no update stops its jobs and the
engine is not draining. Any `reread` of the files replaces the staged read, with its own or
with nothing. Its answer adds `staged_read`: `{name, actor, at}`, or `null` when nothing is
staged. `name` is the first 12 hex digits of the plan's token; `staged_read` shows only the
name, while `status`'s `update.token` (§4) shows the whole plan token of an update that stops
its jobs. `actor` is the request's `claimed_actor`, which an armed
perimeter sets to the authenticated spelling. `at` is engine time, written as `engine_now` is.
The optional field `read` names a staged read, and its absence selects the files on disk.
`reread` with `read` previews it again against
the engine's state now; it reads no file and changes nothing staged. `update` with `read`
applies it: the worker is fed the read's captured bytes, not the files on disk, and the same
preparation checks and admission run against the engine's state now. A `read` must equal the
staged read's name; the whole token, a shorter prefix or any other value is refused
`stale_plan` before anything is written. Both verbs then check that the worker read that
plan: an answer that does not name the staged plan's token, as from a worker of another build
that ignores the plan it is given, is refused `engine_error` before admission; nothing is admitted or applied, though that
worker may have stored a plan directory. An
`update` without `read` drops the staged read. An applied update drops it, and so does an
equal candidate's answer that removes its plan; a refused one keeps it.
One preparation runs at a time, a `reread`'s or an `update`'s. A `reread` meanwhile is refused
`update_in_progress` with no `names`. An `update` meanwhile is refused `update_in_progress`
with empty `names`, unless it reuses the preparing request's id: an exact retry joins that
preparation, and the same id with another `read` or actor is refused `request_id_reused`. A
request under another baseline is refused `baseline_mismatch`. A `reread` while an update stops its jobs, or while the engine
drains, writes no plan.
The fields are additive; a client may ignore them, and no version step is needed (DL-217).

The fingerprint binds operation, baseline, actor and `read` when the request names one
(DL-569), excluding source bytes,
artifact identity, prepared revision, wait and retry_only. Lookup happens before
source reads. A matching in-flight request joins one preparation; a retained
request returns its original admission/application. `retry_only` with no known
request returns `invalid_argument` without preparing or submitting new work.
Request-ID reuse and retention follow §3. The CLI prints the ID before writing.

Admission returns `decision: admitted`, `request_id`, `stop` and `application`.
With wait, the `update_window_s` of §4's `status` applies after preparation; timeout
returns `pending: true`. Application has rev, catalog_hash, added, changed,
removed, restored, stopped choices and `seed_only` (`[job, before, after]`;
empty for a record without it, DL-533). Public replies contain no artifact key.
Refusals carry `names`. Their codes include `stale_plan`, `update_in_progress`,
`tree_active` and `engine_draining`.

An equal candidate adds `unchanged: {rev, catalog_hash}` to the successful
answer, with `decision: admitted`, `stop: []` and `application: null` (DL-478).
Equality requires the applied catalog hash, job order, runtime profile,
marks and reasons, captured bytes and mapping, and the live runtime profile.
Nothing is admitted or recorded, no revision advances, and nothing stops.
The prepared plan directory is removed when possible; cleanup errors are tolerated.
Wait returns at once (DL-478).
An edit to comments, whitespace or settings is applied with its changed capture.
A change in lowering is applied with unchanged sources (DL-468).

Ordinary stopped jobs rerun as another attempt of the same run, are held when
marked, or get no follow-up when removed. A recorded stopped choice of `none`
means no follow-up of its own.

An update never restarts a box (DL-559). One that changes box membership (a job
added, removed, moved to another box or retyped that is a BOX or has a box in
either catalog) is admitted only when its stop set is empty and every job of the
touched trees is quiet: its row is not QUE_WAIT, STARTING or RUNNING and the
engine owns no process of it. The touched trees are the top-level ancestor of
each such job in each catalog that has it, with every descendant in either
catalog. Otherwise it is refused `tree_active`, and `names` lists the stop set
and the jobs of those trees that are not quiet. An admitted one stores
`restart_boxes: []` and applies in its admission step, before any box can open
a run. A job outside every box that is no BOX in either catalog is added,
removed or retyped as any other job, with its stop.

An intent that names roots in `restart_boxes` is refused at start by name and
never completed (DL-562).

An edit only to `job_env` advances the configuration revision without
changing job-definition hashes or stopping jobs, including while boxes run
(DL-447). Running attempts keep their recorded environment. Later dispatches
and replacements use the new map. A `kill_signals`-only update likewise
changes no job definition and stops no job. Later KILLJOB effects take the new
list; a `kill` line already written keeps its list (DL-462, DL-576).
A `job_exec`-only update also changes no job definition and stops no job.
Later launches take the new value; an attempt that runs keeps the way its
command was composed (DL-586).

Preparation uses the engine's startup cwd/environment and an isolated Python
worker. The server deadline is 120 seconds. The `reread` client waits 130
seconds: the deadline plus its own 10. The `update` client adds the 5-second
decision window and, with `wait`, the `update_window_s` it reads from `status`
before it sends. Cancellation terminates, allows two seconds,
then kills and reaps. OS process creation/reap has no unconditional deadline.
A host-setting edit requires a restart before update. A JIL-only launch
refuses both commands; changing its definitions requires a fresh run root.

**No controller lease,** by choice (DL-41a). `sendevent` is multi-writer
by AutoSys nature, and the engine's single-writer loop serializes every
injection. The supervisor tier and its lease are retired (DL-424).

**Error codes** (DL-272). Every `ok: false` answer carries a `code`:
headerless answers, query errors and the `ok: false` lines of a
`subscribe` stream included. A code names the reason, never the outcome.
The outcome markers `refused` and `decision` keep their meaning, and one
code can appear
under more than one outcome: `unknown_job` is a query error under
`status` and a refusal under `sendevent`. An `unknown` outcome never
carries `refused`, whatever its code.

A rejected answer's `code` is the one its `decision` record stores
(DL-428). An exact retry is answered from that
record, so it answers the same code as the first answer. A `decision`
record may store no code. An answer
replayed from it omits the field, so a client must tolerate a missing
`code`.

`code` is an additive field: consumers ignore what they do not know
(above), so a client that does not read it keeps working. A code is
never renamed in place; a new code, or a retired one, is a decision-log
entry. `transition_violation` is a retired code, and this engine never
answers it (DL-353). This engine answers none of the election,
routing-table and seal codes DL-424 excludes: `stale_epoch`, `lineage_lost`,
`period_sealing`, the host codes (`unknown_host`, `host_quarantined`,
`host_evicted`, `host_already_evicted`, `force_needs_actor`,
`host_not_quarantined`, `host_no_deadman`, `host_never_contacted`,
`eviction_bound_pending`) and the seal codes (`seal_retry_mismatch`,
`seal_in_flight`, `no_lineage`, `stage_digest_mismatch`, `nothing_staged`,
`seal_input_after_cutoff`, `seal_not_settling`, `seal_not_quiescent`,
`seal_supervisor_unproven`, `seal_run_unaccounted`, `seal_retry_horizon`,
`seal_refused`, `seal_timeout`).

The client action says what a client does next:

- **re-read; retry a mutation only under the same request_id**: the
  outcome is unknown (§3). Re-read first. A mutation is retried only
  under its original `request_id`, with the same envelope. A query has
  no id to retry under.
- **re-read then decide**: the state moved, or the request named a
  stale view of it; read again before composing anything.
- **fix the request**: the request is wrong as sent; sending it again
  unchanged gets the same answer.
- **wait**: a condition clears on its own; send again later.
- **operator**: a person has to act on the estate or the engine.

| code | outcome class | reasons | client action |
|---|---|---|---|
| `peer_unauthenticated` | refused | access control is armed and the peer has no kernel credential | operator |
| `malformed_request` | refused | the line is not a JSON object | fix the request |
| `unsupported_version` | refused | `v` is not integer `5`; v1 through v4 refuse by name with their retiring entries, other values as unknown (DL-498) | fix the request |
| `access_denied` | refused | the perimeter denies this principal the `cmd`, or the peer may not use `as`; it classifies the inner `cmd` alone (`docs/access-model.md` §5, §10) | operator |
| `internal_error` | unknown | a handler raised | re-read; retry a mutation only under the same request_id |
| `unknown_cmd` | refused | `cmd` names no command | fix the request |
| `invalid_argument` | refused, query or stream | a field is absent or has the wrong shape or type, a `kill_signals` list is invalid or attached to another verb, or a `request_id` begins with the reserved prefix `engine:` (§3); `error` names the field | fix the request |
| `plan_cycle` | query | the AND-success skeleton has a cycle, so `plan` is disabled | operator |
| `unknown_job` | query, or refused on a mutation | the job is not in the catalog (for `status`: in neither the catalog nor the store) | fix the request |
| `transitions_unavailable` | query | the start could not settle the transition rows for this run; `error` gives the reason, and the answer asserts no entries, coverage, continuity or history (DL-536) | operator: fix the cause `error` names; the rows are still committed, and the next start tries again |
| `history_unavailable` | query | `history` cannot serve the page: the start could not settle the history index for this run, the page shows one run number twice, or a run on it, or the opening above it, opened under a configuration rev the store holds no row for, or a run on it has no opening entry with a rev though the index names one; `error` gives the reason (DL-540, DL-555) | operator: for an unsettled index, fix the cause `error` names, and the next start settles it again; a run number shown twice or a missing configuration row stays until retention drops those openings |
| `no_journal` | stream or query | the run has no store to stream, or to read `transitions` from | operator |
| `backfill_refused` | stream | the backfill met a store it cannot read as this estate's | operator |
| `unknown_verb` | refused | `verb` names no `sendevent` verb | fix the request |
| `unknown_status` | refused | `CHANGE_STATUS` names no status | fix the request |
| `status_not_injectable` | refused | `CHANGE_STATUS` names a status an operator may not send (`QUE_WAIT`) | fix the request |
| `baseline_mismatch` | refused | `baseline_id` differs from the engine store's identity (DL-424, DL-428) | re-read then decide |
| `expect_required` | refused | a mutation that addresses a row carries no `expect` | fix the request |
| `request_id_reused` | refused | the `request_id` was admitted for a different command | fix the request |
| `engine_shutting_down` | refused | the engine shut down before the input was admitted | wait |
| `decision_timeout` | unknown | no decision arrived within the window | re-read; retry a mutation only under the same request_id |
| `apply_faulted` | refused | applying the command on a fork of the engine's state raised, so it was refused before it was logged (DL-292, DL-320) | operator |
| `precondition_failed` | rejected | the addressed entity is not at the revision `expect` names | re-read then decide |
| `schedule_halted` | rejected | `STARTJOB` or `FORCE_STARTJOB` names a job with a schedule halt | read `status` for the fault |
| `schedule_fault_unresolved` | rejected | qualification under the current definition and state failed for `CLEAR_SCHEDULE_FAULT` | repair the reported cause |
| `schedule_not_halted` | rejected | `CLEAR_SCHEDULE_FAULT` names a job with no outstanding schedule fault | read `status` |
| `clock_regressed` | engine invariant failure | a stamp below the admission frontier reached `Frontiers.admit`; real-domain admission keeps stamps between the frontier and engine time (DL-493), so valid control requests cannot emit it; direct guard calls and backdated in-process virtual inputs can | engine bug |
| `stale_completion` | rejected, stored only | the stale-completion gate rejected an engine-made completion; it is stored, and no client request is answered with it | none |
| `stale_occurrence` | rejected, stored only | the selected scheduled tick no longer matches the job's pending occurrence | none |
| `engine_apply_faulted` | rejected | applying an input on a fork of the engine's state raised, and its time half applied alone, so the input was logged with this rejection and only its time half applied: it is quarantined (DL-320). The live engine stores it for an engine-made input. Replay stores it for any input admitted with no decision whose apply raises the same way, a control input included. Like every stored code, an exact retry of that control input is answered with it | operator |
| `engine_error` | refused | an engine refusal whose raise site names no code | operator |
| `engine_draining` | rejected | the mutation was admitted after `stop_requested` (a SIGTERM or `engine_stop`, below): it is logged with this rejection and only its time half applied; an exact retry is answered with it (spec-drain) | wait |
| `stale_plan` | refused | the plan was diffed against another configuration rev or catalog than the engine runs (its revision or its catalog hash), the internal plan predates the engine (no estate directory), or the `read` a request names is not the staged read (DL-569) | run reread or update again |
| `update_in_progress` | refused | another reread or update is preparing, or an update is stopping its jobs; `names` is empty (DL-569) | wait |
| `tree_active` | refused | the update changes box membership while it would stop a job or a job of a touched tree is active; `names` lists the stops and the active jobs of those trees (DL-559) | operator: stop or wait for the named jobs, then update again |
| `not_a_command` | refused | `SEND_SIGNAL` names a box or a file watcher (DL-586) | fix the request |
| `job_not_running` | refused | `SEND_SIGNAL` names a job with no attempt whose spawn record the engine has seen (DL-586) | wait |
| `stop_in_progress` | refused | `SEND_SIGNAL` names a job whose attempt is being stopped (DL-586) | operator |
| `not_exec_composed` | refused | `SEND_SIGNAL` names an attempt whose command was not composed with `exec`; `error` says why: `engine.job_exec` was off at its launch, or the command is not a program by its path with plain arguments (DL-586) | operator: turn the setting on, or put the command in a script; the next launch takes signals |

The update refusal rows are `update`'s refusals (DL-432): each writes nothing, and the
answer's `names` lists the jobs or boxes it concerns. An `update` while the
engine drains is refused with `engine_draining`, and nothing is logged.

## 3. Mutating verb: sendevent

```json
{"cmd": "sendevent", "v": 5, "baseline_id": "…",
 "request_id": "…", "verb": "CHANGE_STATUS",
 "payload": {"job": "nightly", "status": "SUCCESS"},
 "expect": {"job:nightly": 12}, "claimed_actor": "alice@host"}
```

Each `verb` names exactly one oracle `EventKind`, but the set is not the
whole alphabet. `CHANGE_STATUS` is the wire name of `STATUS`. `TIMER`,
`MUST_START_ALARM` and `MUST_COMPLETE_ALARM` are the engine's own and have
no wire door. Every admitted command is recorded in the store with `source=control`
(DL-428).
The store (`engine.db`, DL-428) is the audit trail of engine decisions,
and no second log carries them. A run started without a store has no audit
trail. It is the same run `subscribe` refuses in §5, and not a
configuration an operator meets.
Access decisions at the DL-146 perimeter go to the perimeter journal
(DL-148, `docs/access-model.md` §6) and never enter the store. Every tier
denial (`access_denied`) attempts a receipt there, and a failed receipt
write still denies. Every admission of a request that required the ops
tier or higher writes a receipt there, best effort (DL-146).

| verb | `payload` | notes |
|---|---|---|
| job verbs | `job` | `STARTJOB`, `FORCE_STARTJOB`, `CLEAR_SCHEDULE_FAULT`, `KILLJOB`, `ON_ICE`, `OFF_ICE`, `ON_HOLD`, `OFF_HOLD`, `ON_NOEXEC`, `OFF_NOEXEC`, `DISARM` *(DL-158)*, `RELEASE_RESOURCE` *(DL-256)* |
| `KILLJOB` | `job`, optional `kill_signals` array | Without an override the current engine policy applies (DL-462, DL-498). |
| `SEND_SIGNAL` | `job`, `signals` array | Sends the signals to the running command's process; no state moves (DL-586). |
| `SET_GLOBAL` | `name` (a non-empty string), `value` (a string) | the empty string is a legal value: `v(G) = ""` is a legal condition, so an operator must be able to satisfy it |
| `CHANGE_STATUS` | `job`, `status`, optional int `exit_code` | injected as `STATUS`, keeping overwrite parity |

Every string a payload carries must be a **Unicode scalar string**. An
unpaired surrogate is refused at the door (DL-228). The rule covers
the strings a verb reads. A field the verb does not read is never copied
or recorded in the store.
PR-10a's seal obligation resolves to DL-424; scalar validation is DL-228's rule.

The engine holds every event that comes from outside it to one payload schema
per kind, whatever its door: this socket, an embedder's `inject` or `submit`,
a rehearsal's scenario file, or an adapter's result (DL-554).

| kind | schema |
|---|---|
| every job event, `TIMER` included | `job` a string |
| `STATUS` | an injectable `status` or an integer `exit_code`, each checked when present; `run_number` absent or an integer from -2^63 to 2^63 - 1; `hold` a boolean; `ended_at` an ISO 8601 timestamp string; `cause` a string |
| `SET_GLOBAL` | `name` a non-empty string, `value` a string |
| `STARTJOB`, `FORCE_STARTJOB`, `TIMER` | `deferred_cause` a string when present |
| `KILLJOB` | `kill_signals`, when present, an array of at most 64 supported positive integer signals ending in KILL (9) (DL-576) |
| `SEND_SIGNAL` | `signals`, an array of 1 to 64 supported positive integer signals, in order (DL-586) |
| every kind | every field can be recorded: its name a Unicode scalar string, its value in the store's grammar, with no float and no lone surrogate (ss3.2, DL-228) |

A boolean is never an integer. Any other integer, an `IntEnum` member
included, is taken as its plain value. A field the schema does not name is
left as it is. A fresh event that breaks the schema is refused with
`invalid_argument`, naming the field, what it expects and what came. Nothing
is logged and no index is consumed. An adapter's result that
breaks it stops the engine before the result is recorded. A replay is not a
fresh event: a stored record keeps what its build admitted.

A first accepted stop can change the job revision while its logical status remains
`RUNNING`. During an update stop, the status row still shows the job's actual run
status and its attempt shows `STOPPING`, the cause and when the stop began. A stale
`KILLJOB` is rejected. A fresh one is acknowledged without a second stop or a
replacement run. Its reply carries `stop_noop` with reason `first_stop_pending`,
the protected job, run and attempt with the first cause, and the resulting job
revision. An exact retry returns that receipt even after the first stop settles.
When the landed outcome leaves only an unpaid replacement, the job revision
moves again. A fresh kill can end the logical run and supersede the replacement
without sending a signal to the old attempt (DL-593).
When the shared cascade cap rejects a terminal input, the journal retains the
rejection and the authenticated process outcome. The job can still show
`RUNNING` with no live attempt. An operator can resolve that logical run with
revision-qualified `KILLJOB` or `CHANGE_STATUS`. The process outcome stays intact.

`CLEAR_SCHEDULE_FAULT` requires ops authority and the job revision in `expect`.
It qualifies the current schedule for future work and records the interval left
unaccounted. For a `start` halt, it also dry-qualifies the failed operation
against the accepted definition and current state at the clear instant. It
checks the failed local calculation even if a current start gate would skip
it. The engine discards all tentative effects of qualification. A failed
qualification leaves the earlier halt active (DL-596).
A successful clear enables strictly future slots. A valid schedule with
no future slot clears to dormant. The job keeps its hold, ice and attempt obligations.
An unfinished terminal step can complete in the same transaction. A previously
authorized replacement keeps its original identity and awaits its normal delivery path.
The clear creates no start and does not repeat an earlier refused opportunity.
An exact retry returns the retained decision. A stale revision is rejected before qualification.
For a `decision` halt, clear qualifies the affected job's decision with its
original attempt context, current definition and current state (DL-598).
An undated job becomes eligible for a new input. Clear creates no schedule
or replacement attempt for it.
A successful clear of a job in `QUE_WAIT` asks for a full queue scan in the same
input, as `OFF_HOLD` on a waiter does (DL-600). A cleared waiter that fits leaves
the queue on the start it already has. A held waiter stays queued. Another waiter
whose readmission fails in that scan is halted with a receipt in the clear's
decision. A rejected clear, or the clear of a job outside `QUE_WAIT`, runs no scan.

`DISARM` (DL-158) clears the job's SEM-32 armed latch and does nothing else:
no status move, no start, no wake, no timer touched. A target with no
latch is an accepted no-op recorded in the store, the `OFF_HOLD` shape.
The verb is legal at any time. It drops only the latch
visible at application time: `applied` does not inhibit a later arm, and
it cancels no start already out of the latch. The trace marker is
`DISARM`. `SCHED_DISARM` stays the engine's own marker for
scheduler-caused drops (the Q3c box fold). The durable audit distinction
is the trace reason, not the decision's revisions map. The oracle records
`sendevent DISARM` for a real drop and `sendevent DISARM (no latch)` for a
no-op. The revisions map cannot tell them apart, because it carries every
revision the batch moved, the target's own timers included. A timer of
the target's due at the DISARM's instant fires in the same batch and moves
the target's revision whether or not the latch was set (DL-233).

Seal-time disarm is outside the design (DL-424).

`RELEASE_RESOURCE` (DL-256) is the vendor's `sendevent -E RELEASE_RESOURCE
-J job`. It is a job verb and takes the job verbs' whole contract: the
payload, the mandatory `expect` on `job:<name>`, recording in the store
at admission, and replay. It adds no frame, field or record kind. It adds one kind to
the event alphabet, under protocol-evolution §1's rule: the alphabet
grows only as an entry-in-service, reader and writer in one release, in
protocol-evolution §2's order. The verb gives back every resource unit
that a job that is not live (not `STARTING` or `RUNNING`) still holds,
and wakes the queue (DL-256). No status moves. The units are on the
job's row, so a release moves the job's revision. A job holding
nothing, and a live job, whose units belong to its run, are accepted
no-ops recorded in the store. The trace marker
is `RELEASE_RESOURCE`, and its reason names the outcome:
`sendevent RELEASE_RESOURCE (frees …)`, `(nothing held)`, or
`(no effect: <status>; …)` naming the live status, such as
`(no effect: RUNNING; …)`.

`SEND_SIGNAL` (DL-586) is the vendor's `sendevent -E SEND_SIGNAL -J job -k
n[,n...]`. It takes the job verbs' contract: the mandatory `expect` on
`job:<name>`, recording in the store at admission, and replay. It adds one kind
to the event alphabet under protocol-evolution §1's rule, one payload field
and the four refusal codes of §2; no frame and no record kind. The engine
decides it in its single writer against the job's current attempt, before
the input takes an index. It is refused when the job is unknown
(`unknown_job`), is a box or a file watcher (`not_a_command`), has no attempt
whose spawn record the engine has seen (`job_not_running`), has an attempt
being stopped (`stop_in_progress`), or has an attempt whose command was not
composed with `exec` (`not_exec_composed`). That last fact is the attempt's
own, kept by its launch: an update that changes `engine.job_exec` reaches the
next launch only. An admitted SEND_SIGNAL moves no state, wakes nothing and has
no follow-up; the oracle takes it as a no-op. Once its decision is durable,
the engine writes one `signal` line with the list to the attempt's wrapper
([wrapper-protocol §2a](wrapper-protocol.md#2a-the-inputs-after-the-spec-line)),
which sends each signal to the command's process, its leader, not its group.
No reply follows. A line that cannot be written is one line in the engine's
log. A command that dies of a signal ends as any death by signal does: the
wrapper records `signaled`, and the job is TERMINATED (E8). The admission
proves that the spawn record was seen and the command was composed with
`exec`, not that the program has replaced the shell: a signal that arrives
while the profiles still run reaches the shell. A replay applies the input
as the same no-op and writes nothing; a restart resends nothing, since the
attempt ended with the engine that admitted it.

**`expect` is mandatory** (DL-84, DL-90). It names the
addressed entity, `job:<name>` for a job verb and `global:<name>` for
`SET_GLOBAL`, and nothing else, at the revision the caller read from a §4
query. `0` means the entity has no row yet; that is how a conditional
create is expressed. A command with no `expect`, a malformed one, or one
naming any other key is **refused**: nothing is admitted, no index is
consumed, and the log says nothing about it.

`request_id` is required. Without one a timed-out command cannot be
retried safely, because nothing could recognise the retry as one. An id
that begins with `engine:` is refused as `invalid_argument` (DL-297): the
engine names the inputs it makes itself `engine:<index>`, so the prefix
is reserved.

An exact retry (same id, same fingerprint) is answered from its original
decision and takes no second index. With an access map configured
(DL-147), the retry route runs **after** the perimeter admits the
request. Admission decides under the current policy, so a caller who has
lost the tier since the original is denied at the boundary before the
retry route is reached (`docs/access-model.md` §5, §7). A reused id under
a *different* command is refused as a collision. `expect` is part of the
fingerprint, so the same verb at two revisions is two commands.

**A `sendevent` collision refusal carries the id's earlier decision**
(DL-217). When the id already holds one, the refusal adds
`"original_decision": {index, request_id, decision, reason, code, revisions}`,
the decision's own fields. `code` is the stored one. It is null on an
application and on a decision that stores no code (§2, DL-272). The
answer stays a refusal of this request: `ok: false`, `refused: true`, and
the read header of the engine that answered. The nested decision belongs to
the earlier command and is never this request's outcome. An id admitted but
not yet decided carries no `original_decision`.

**Recovering a lost answer.** The fingerprint covers `baseline_id` and
`expect`. A retry must place the values its original placed, not values
re-read after the loss. `dsl41 sendevent` prints the id, those two
values and the actor claim on stderr before the first write, as the flags
`--request-id`, `--expect`, `--baseline` and `--claimed-actor` (DL-391), and
repeats them in the exit-4 advice. Re-running the original arguments with
them gives these answers:

- the original was decided: the retry is answered from that decision and
  takes no index. This holds after the entity moved and after a restart,
  while the store retains the original decision (DL-428);
- the original was never admitted: the retry is a fresh command at the
  pinned `expect`. It applies if the entity is still at that revision and
  is rejected if it moved;
- the actor claim differs, because the retry ran as another user or host,
  or an access map stamps a different principal than it stamped on the
  original: the envelope differs, and the answer is a collision carrying
  `original_decision`, not a replay.

This recovery holds within one protocol version and while the store
retains the request's records (DL-428). Journal retention defaults to
90 days. Pruning also depends on the snapshot and open work; it is not
an exact expiry at 90 days. Pruning evicts the corresponding decisions
from the retry index. A pruned id is free again, so a late resend can be
admitted as new work. An unchanged baseline does not prove that the id
is still retained. Do not use an expired retry to recover an unknown outcome.

`baseline_id` must match the engine's. A revision read from another
baseline names nothing here.

One engine holds a run root (`leader.lock`, DL-99), so a request names
no leader term.

`claimed_actor` is optional and is exactly what its name says. There is
no authentication at this tier (§7), so it is recorded as the caller's
claim about itself and is never treated as a principal. With an access
map configured (DL-147), the server authenticates the peer by kernel
credential. It stamps ordinary requests with `os/<name>` and admitted `as`
requests with `app/<user>` before anything is fingerprinted or logged
(`docs/access-model.md` §§3, 9; DL-146, DL-499). Without an access map the field
stays a claim.

**The response is the decision, not the receipt:**

```json
{"ok": true, "kind": "ON_HOLD", "decision": "applied", "index": 12,
 "request_id": "…", "revisions": {"job:nightly": 13}, …header…}
```

`ok` is true only for `decision: "applied"`. The other three outcomes are
three different facts, not one failure. A client must be able to tell
them apart from the answer alone:

| outcome | on the wire | what happened | the caller's next move |
|---|---|---|---|
| applied | `ok: true` | the oracle applied it | — |
| **refused** | `ok: false`, `refused: true` | nothing admitted, no index consumed, **nothing in the store** (a perimeter denial attempts its own synced receipt first, and denies whether or not it lands, access-model §6) | this request never happened: fix and re-send. A refused retry says nothing about its original, which may have applied (DL-217) |
| **rejected** | `ok: false`, `decision: "rejected"`, an `index` | the engine recorded a rejection, such as `precondition_failed` or `engine_draining`; its batch's time observation applied (DL-429) | re-read and re-decide; an exact retry returns the same decision |
| **unknown** | `ok: false`, and neither marker | admission is uncertain: no decision arrived within the window below, or a handler raised | re-read. Retry **only** under the same `request_id` |

So `refused: true` carries meaning by its absence. It appears on every
`ok: false` that says nothing was admitted, including the shared doors: a
malformed frame and a wrong `v`. An `ok: false` that carries neither
marker therefore means uncertainty, not a fourth kind of no. Two answers
have that shape: the no-decision timeout below, and the internal-error
answer of a handler that raised (§2). A client reads both as `unknown`.
`dsl41 sendevent` spends a distinct exit code on each outcome (0/2/3/4).
It prints its `request_id` and pins on stderr before every write
(DL-217), and repeats them as retry advice when the answer is `unknown`.
They are the only thing that makes that retry safe.

The server waits for the decision rather than acknowledging admission,
because a precondition whose outcome the caller cannot see is not a
precondition. If none arrives within 5 s, it answers that it does not
know and says to re-read before retrying. The command may be durably
admitted and about to apply.

Job arguments are validated against the catalog, because vendor
`sendevent` errors on an unknown job rather than queueing it. That check
precedes the `expect` check, since the payload is what says which entity
is addressed. `CHANGE_STATUS` carries one deliberate exception (SEM-07):
`"JOB^INST"`, where `INST` is a declared `insert_xinst`, is a legal
target even though no such job is in the catalog. Overwriting the store's
pseudo-entity is how an operator satisfies a cross-instance atom the
sandbox cannot see. Other job verbs stay catalog-only: starting or
killing a ghost is meaningless.

Composing that command's `expect` has one corner. Before the row exists,
`status JOB^INST` **refuses**, because the name is in neither the catalog
nor the store. A refused read is revision `0`, which is exactly what the
conditional create names, so the bundled composer reads it that way. Once
`CHANGE_STATUS` has created the row, `status` answers it like any job.

`status` must be one of the injectable statuses: `INACTIVE`, `STARTING`,
`RUNNING`, `SUCCESS`, `FAILURE` or `TERMINATED` (DL-264). `QUE_WAIT` is
refused. It is an internal state of the capacity owner (DL-50), and the
oracle gives an injected `QUE_WAIT` no meaning. The refusal comes before
the store append, so it consumes no log index, and it lists the
injectable set. Whether the vendor's `sendevent -s QUE_WAIT` is legal is
not known; this is a stated support limit, not a claim about the vendor.

## 4. Query verbs (frozen response shapes)

Queries are served by the engine holding the run root's `leader.lock`.
There is no lineage or anchor proof at the read door (DL-424).
DL-133, PR-03 and CM-14's lineage/read-fence clauses resolve to DL-424.
The engine re-proves it holds the run root before it applies an input
or writes a snapshot (DL-99, DL-100).

No `subscribe` line carries the read header (§2, DL-148). A subscription
is not a revision-bearing read (§2, DL-148).

Every query is a **pure projection** of (oracle, catalog, scheduler,
spool paths), and `transitions` and `history` of the store's rows. None
changes protocol-visible engine state, and none inserts a store row. `status` does refresh one private cache, the
`spec_drift` re-hash below. Queries are safe to serve from the engine's
task because `feed()` never yields, so a handler can never observe a
half-applied event.

Every §4 query that is answered carries the read header in addition to
the fields listed below. The internal-error
answer is headerless (§2, DL-148). These are the reads an
`expect` is composed from: per-job `state_rev` in `status`,
and `global`/`globals` for a named global. Revision-bearing reads come
from the one engine that holds the run root's `leader.lock` (DL-90,
DL-99).

### `status [job]`

A scheduled row adds `next_scheduled_at` when it has a committed pending
occurrence. For a named job, `schedule_accounting: true` requests retained
settlement intervals and an `open_busy` count through the observed engine time.
An unavailable count is `null`. The query leaves the schedule unchanged (DL-591).


A row may add `reread: {change, action}` (DL-463).
`change` is `changed` or `removed`.
`action` is `rerun`, `hold` or `remove`, the same values
as the preview's effects, with the first-match rule in §2's reread forecast
(DL-559), or `null` when the forecast assigns no action.
It is the staged read's forecast
at the time of its read, not a live plan (§2): it is there while a read is staged and goes
with it (DL-569). It is absent for unmarked rows. The CLI appends an annotation and the TUI
marks the row (DL-570); a client may ignore this additive answer field.

`{"ok": true, "jobs": {<name>: {…}}, "spec_drift": bool|null}`. Omitting
`job` returns every catalog job unioned with every store row, so
`CHANGE_STATUS`-created ghosts appear.

Per job: `status`, `status_at`, `run_number`, `exit_code`, `on_ice`,
`on_hold`, `on_noexec`, `armed` (the SEM-32 latch: an armed job looks
INACTIVE, but the next condition edge starts it, DL-54), `started_by` (the
trace cause of the most recent start; null = never started, DL-68),
`state_rev` (the revision an `expect` names for the job, DL-87), `held`
(below), `pending_timers` (a list of `{due, kind}`), `log_out` / `log_err` (the runner-design §6
append targets stored by the CURRENT run's latest dispatched attempt,
including after completion; null before dispatch; never re-expanded
from the current catalog or environment (DL-447); CMD only), `job_type`
and `box_name` (catalog placement, so a tree renders
without a second query; null for ghosts).

A job with a schedule halt adds `schedule_halt: {site, position, cause}`.
`site` names the job, operation, last trustworthy boundary, whether it is inclusive,
and the upper bound or occurrence when applicable. A `start` site carries the
scheduled occurrence that faulted (DL-596). When its application failed,
`apply_verdict` names the path a clear must exercise on disposable state (DL-597). `position` locates the calculation
in the deciding input or configuration application. The halt blocks new starts and
leaves control of a live attempt available.

The same `schedule_halt` field reports a `decision` halt on any job, including
one without a schedule (DL-598). The site names the job under evaluation,
the observation instant, the phase and the kind of decision. The kind is
`start`, `readmit` or `member_window`. The site has no occurrence.
`decision_index` counts decision visits in this input, starting at one.
A chart decision carries its original context for qualification.

`held` (DL-94) keeps its place in the row and is always false. It says
nothing about a start that waits: `attempt` (below) reports a start kept
back by an unsettled attempt (DL-528).

`watching` (`{file, interval, min_size}`) is present **only** for a live
FW run. Its interval is the in-flight launch interval, retained until the watch ends
or the engine restarts; a resumed watch uses the applied default (DL-469).
The absence of the key is itself the "not watching" signal
(DL-68).

`attempt` (`{run_id, n, state, after, cause, note, since}`) is present
**only** while the job's current run has an attempt that has not settled,
or while an attempt of the job keeps its starts back (DL-426). `run_id` is
the attempt's identity, `n` its ordinal within its run, `state` one of
`SPAWNING`, `RUNNING`, `STOPPING`, or `ENDED` for one whose outcome is
in, `after` the replaced attempt's stop cause or `exit N` for its retried failing
code N (DL-485; null for a run's first attempt), `cause` the cause of the stop it is taking, and
`since` the ISO-8601 time that stop began, null unless the state is
`STOPPING`. A stopping attempt ends when its wrapper has exited: a command
that survives its KILL keeps it `STOPPING`, shown with that time (DL-576).
A job's next dispatch waits while any attempt of the job is unsettled.
An attempt settles once its wrapper exited, its record was read and its
plan is done. A start decided meanwhile waits as `dispatch_pending` and is
launched once the attempt settles. The attempt of an earlier run that
keeps it back carries `held: true`, and its `note` is `stop in progress`;
`note` is null otherwise. Clients show it beside the status: "RUNNING
(attempt 2, after update_stop)", "STOPPING 12:00:05 (engine_stop)", the
local time the stop began, and "STARTING (held: stop in progress since
12:00:05)" for an earlier run's attempt that keeps the start back.

`interrupted` is present **only** while a job is held for an interrupted
attempt, until its next start (spec-crash): the attempt's display name and
run id, the outcome's kind and cause, its start and end, the signal or exit
code the wrapper saw, the attempt limit when that is why it is held, and
the run number.

`spec_drift` is a lazy comparison of the files on disk with the inputs the engine loaded, at
most every 15 s. `null` means the server holds no fingerprint (DL-65).
An unreadable or deleted captured path counts as drift. A main-config engine compares by the
rule the restart's pending count uses: a file an include or properties glob now matches or no
longer matches counts too, and so does a marks file that appeared (DL-569). It does not
adopt disk changes. `dsl41 reread` reads and stages current inputs; `dsl41 update NAME`
applies the staged read, and `dsl41 update --reread` reads and applies (DL-432, DL-437,
DL-569).

While a read is staged (§2), the answer carries `staged_read`: `{name, actor, at, added,
changed, removed, disk_changed}`. The counts are the read's added, changed and removed jobs.
`disk_changed` says whether the files on disk differ from the read, by the rule of
`spec_drift`, refreshed with it. A client may ignore this additive field (DL-569).

A main-config restart resumes the last applied revision from the store;
estate, lint and `engine.environment` edits stay pending (DL-437).
The host settings named in §2 come from disk at restart. Invalid host
settings refuse startup. A missing plan for an interrupted update
refuses before any write or signal. Legacy invocations retain their
startup checks; the [deployment guide](deploy.md) describes the boundary.

The `status` answer carries `config_rev`, the configuration rev the engine
runs, `update_window_s`, how long an `update` with `wait` waits for its
application (§2), and, only while an update stops its jobs, `update`:
`{"token", "stopping": [jobs]}`, the jobs whose attempts it still waits
for. An attempt an update stops shows its stop cause `update_stop`, and
its replacement `"after": "update_stop"`. Once an update applied, `spec`
serves the applied plan's JIL, and `spec_drift` compares the files on disk
with the applied plan's bytes, so it keeps its meaning: the running
catalog differs from disk. Adopting the files on disk while the engine
runs follows §2 (DL-427, DL-432).

The `status` answer (DL-433)
carries `engine`, the engine lifecycle's state: `STARTING` while a
restart catches up, then `RUNNING`, `DRAINING`. The control socket is
bound before the catch-up, so every verb is served from the restart's
first loop step, and `query` and `status` show the folded state as it
is, attempts still open included. An `interrupted` block carries
`note` when the restart quarantined the attempt: the reason its records
could not be trusted and the pids the restart's start-up scan found carrying its cookie (DL-580).
The other keys and their types are unchanged.

While `transitions` declines for the run (§4 `transitions`), the answer
carries `transitions_unavailable`, the reason text; it is absent otherwise.
A client may ignore this additive field (DL-536).

The answer carries `history`: the history this engine's start began in the
transition rows, the value a `transitions` read of the same store reports as
`history`. It is null with no store, and when any step of the start's settling of
the transition rows failed, even one after the history was written. The engine
keeps it from its start; the answer reads no store for it. A client may ignore
this additive field (DL-541). The terminal UI's details popup takes it with the
row it shows and counts a run's stored refusals only from pages that report it. It
reads the total once, when it opens. The total is exact, "at least N", or unknown;
"unknown" stays until the popup is opened again.

While the start could not settle the history index for the run
([runner-design §7](runner-design.md#7-journal-and-recovery-e1-prod-grade)), the answer
carries `history_unavailable`, the reason text; it is absent otherwise.
A client may ignore this additive field (DL-539).

The answer always carries `archive`, the state of the archive database
([runner-design §7](runner-design.md#7-journal-and-recovery-e1-prod-grade), DL-545).
`state` is `off` when the engine keeps no archive, and the block holds nothing
else, except `reason` when the engine has a store file and `archive_days`
above 0 but was not started by `dsl41 run`, so it prunes without a copy. Otherwise `state` is `working` or `stopped`, and a stopped block carries
`reason`, the text of the archive error. `verified_through` is the highest
live journal seq this engine run has verified in the archive, `null` before
the first verified batch and after a stop until the next one. `histories` is
the count of the root's histories the archive holds, and `last_seq` the last
seq of the newest history list it recorded, both from the last round that
completed and `null` before one. A client may ignore this additive field.

In the real domain, while the wall is below engine time, the answer carries
`clock_hold: {"wall": <instant>, "until": <instant>}` (DL-493). Both instants
use the `status_at` format. It is absent outside a hold and in the virtual
domain. The query reads engine time without remembering a stamp.
`dsl41 query status` prints `wall clock <wall> is behind engine time; ticks
and timers resume at <until>` beside the update notice, using local display
time. JSON carries the key unchanged. The terminal UI does not show it.

The answer carries `engine_now`, the engine's present time: the virtual clock
as it reads, or in the real domain engine time as `clock_hold.until` reads it
(DL-493). It is naive UTC, written as a stored entry's `at` is, also from an
offset-aware clock, and read without remembering a stamp. Nothing the engine decides reads it. A client may ignore
this additive field (DL-541).
The terminal UI dates alarms against it. A job is a problem by alarms while
one of its alarm entries has an `at` at most 24 hours before `engine_now`.
An alarm's `at` is the deadline the engine stamped on it. After a stall or an
outage longer than that window, an alarm raised late for an old deadline is in
the console and not in Problems, and it can keep a viewer that joins then from
seeing a different, recent alarm. The viewer marks the alarm part of Problems
incomplete when a read meets a gap in the stored entries, since an alarm may be
there; no gap is dated by entry times. On a root upgraded in place the mark stays
until an alarm of each kind (`MUST_START_ALARM` and `MUST_COMPLETE_ALARM`) older
than twice the window is stored above the earlier build's gap, or retention prunes
the gap. After a prune an attached viewer keeps the mark until its next scan; a new
viewer scans at its join. The viewer keeps alarm times only while
`engine_now` is known, and rebuilds them by one scan when it becomes known or
steps back by more than the window.

### `catalog`

This is the catalog projection available to clients, at the `read`
tier (DL-432):
`{"ok": true, "catalog": {…}, "catalog_hash", "settings": {…},
"revision": int, "status": {<job>: <status>}, "runs": {<job>: int},
"tombstones": {<job>: [flags]}, "launch": {…}}`. `catalog` is the running catalog's
canonical JSON value, `catalog_hash` its hash, `settings` the estate
settings it runs under, `revision` the configuration rev, `status` and
`runs` each row's status and run number, and `tombstones` the flags each
removed job's tombstone kept (`ON_HOLD`, `ON_ICE`, `ON_NOEXEC`), for the
removed names that kept any. `launch` reports the main-config engine location
and host settings (`run_root`, `as_machine`, `machine_policy`, `access_map`,
`status_hook`, `status_hook_long_running_s`, and `expired_dir` only when it
is set, DL-557), or an empty object for a legacy engine (DL-437). A client may
ignore this additive key.

`settings` holds `timezone`, `timezone_aliases`, `semantics`,
`external_instances` and, for OPS and ADM, `job_env` (DL-447). It holds the runtime-policy
settings with their defaults, such as `job_shell`, `job_profile` and
`std_file_mode` (DL-492), `kill_signals` (DL-462) and `job_exec` (DL-586). It holds
`fw_default_interval_s` only when that is not the default (DL-469).

For OPS/ADM, `environment_view: "ops"` accompanies the applied
`settings.job_env` map (DL-447).
The additive `path_environment` map reports inherited variable names:
an empty string means empty, and `"set"` means nonempty. It discloses
no inherited values. Engine-owned `reread` validates pre-profile paths
against the engine's own state, not this answer (DL-463);
update admission checks the candidate against the engine's captured
startup values again. The four instance variables come only from
the candidate's `job_env`.

READ receives `environment_view: "read"` and `job_env_names`, a list of
names. Both `settings.job_env` and `path_environment` are absent.
The authenticated authority selects the view; request fields and actor
claims cannot select it. With no access map, the owner keeps the full view.
`reread` requires OPS and prepares inputs under the engine identity (DL-463, DL-567).
Redaction removes values; it never substitutes empty strings.

### `trace [since]`

`{"ok": true, "last_seq": int, "entries": [{seq, at, job, transition,
cause}]}`. `seq` is a 1-based position in the oracle's trace; `since` is
exclusive.

Refusals may also carry `start_source` (the input's source), `run_number`
(the job's run when refused), and `refused_status` (its status when refused).
The status entry that begins a run carries that run's `run_number`: its
STARTING, or the SUCCESS of an ON_NOEXEC bypass. No other status entry
carries one, so an injected STARTING has none (DL-537). A start entry
reads `{"seq": 1, …, "transition": "INACTIVE->STARTING", "run_number": 1}`.
Unset fields are omitted. These are optional answer fields under DL-217.
Missing provenance means an unknown origin; clients must not infer it from `cause`.

Under DL-432, the `trace`
answer may hold lines that name no job (`"job": ""`) and move no state.
`RESTART` opens the trace of an engine restarted from a snapshot (the trace
covers what follows it). `CONFIG` marks where an update's application stands
between two inputs; its `cause` is `configuration rev N`, the rev the
entries after it run under.

### `transitions`

The trace entries the store committed with their records (DL-536,
runner-design §7), paged by key. It is a `read`-tier query. For a run root,
the read and the shaping of the whole answer run on a thread and a
read-only connection of their own, off the engine's loop, in one short read
transaction, so a read never holds up an admission. Shutdown stops a read
in flight: the statement it runs, any later statement and the sizing of its
answer all see the stop. Shutdown waits up to 5 seconds for the read's
thread, then reports the read it abandons and goes on.

Request fields, each optional:

- `cursor`: `[seq, n]`, a row key, two integers from 0 to 2^63 - 1. A page
  holds the rows after it (`forward`) or before it (`backward`). Null starts
  at the oldest row (`forward`) or the newest (`backward`).
- `direction`: `forward` (the default) or `backward`.
- `limit`: a non-negative integer, 500 by default, cut to 5000.
- `job`, `transition`: exact filters, each answered through an index.
- `counts`: up to 64 transition names to count.
- `history`: the `history` an earlier answer carried.

A malformed field answers `invalid_argument` naming it. A run with no store
answers `no_journal`. Counts whose answer alone passes the byte cap answer
`invalid_argument` naming `counts`; so does counts that leave too little room
for one entry even with its texts cut, until fewer names are counted. When
the engine's start could not
settle the transition rows (runner-design §7), every request of that run
answers `transitions_unavailable` with the reason, and asserts no entries,
coverage, continuity or history; `status` carries the same reason, and the
next start tries again.

```json
{"ok": true,
 "entries": [{"seq": 41, "n": 0, "at": "2026-07-01T08:00:00",
              "job": "j", "transition": "INACTIVE->STARTING",
              "cause": "STARTJOB event (control)", "run_number": 1}],
 "next": [41, 0], "more": true,
 "floor": 12, "expired": false, "pruned": [],
 "covered": [[41, 90]], "gaps": [],
 "watermark": 90, "history": "5f0c…", "continuous_through": 90,
 "counts": {"j": {"RUNNING->FAILURE": 2}},
 "counts_covered": [[12, 30], [36, 90]], "counts_gaps": [[31, 35]],
 "baseline_id": "…", "applied_index": 17}
```

Two moments shape the answer. When the request is routed, the engine takes
`watermark`, the journal seq it has reached, and the header's
`applied_index`, the index applied then. The read then sees the store at
its own, later point: the rows, the retained floor (`floor`, the oldest
journal seq it holds), the coverage and the histories come from that read.
Every seq the answer names (entries, `next`, the intervals, the counts) is
at or below the watermark; a row committed after routing waits for the next
page. A prune between pages, or between routing and the read, can remove
rows the cursor had not reached. A forward cursor then expires: `expired` is
true and `pruned` lists, at or below the watermark, the seqs from the cursor
to the newest removed row. A forward cursor at the last row of `floor - 1`
had reached every removed row and does not expire. A backward cursor below
`floor` expires with every seq up to it. A cursor at or above `floor` never
expires.
A backward cursor below `floor` at seq 0, or with the watermark at 0, has no seq
up to it at or below the watermark and does not expire. A forward cursor at seq 0
lists from seq 1, the first journal seq.

`entries` are in key order whatever the direction. Each has the `trace`
entry's fields, written as `trace` writes them (`at` included), unset
optional ones omitted, with `seq` the journal seq of its record and `n` its
ordinal there. A row is the entry as it was committed: a row written before
the start entry carried its number (DL-537) has no `run_number` on its
start, so a stored STARTING row without the field proves nothing there.
`next` is the cursor that continues the page in its
direction: the key of its last entry in that direction, or the request's
cursor when the page is empty; it is never above `[watermark, 2^63 - 1]`, so
a cursor past the watermark goes on from the watermark. `more` says whether
to ask again that way.

The whole encoded answer, header and counts included, is at most 1 MiB. A
page may hold fewer entries than the limit and the cap allow; only `more`
says whether entries remain. An entry too large to fit alone comes alone,
its longest texts cut to the longest prefixes that fit, with `"cut": true`,
and `next` passes it.

`covered` and `gaps` are seq intervals, both ends included, over the seqs
the page spans at or above `floor`: from the cursor to its last entry, or
to the end of the retained journal when nothing remains that way. For a null
cursor the span starts at `floor` (`forward`) or ends at the watermark
(`backward`). A forward cursor past the watermark spans no seq, so `covered` and
`gaps` are empty; a backward one spans up to the watermark. A page that holds no
entry and says `more` spans the seq where its span starts (`forward`) or ends
(`backward`) when that seq is at or above `floor` and at or below the watermark,
and no seq otherwise. A gap holds seqs with no complete rows; an absent row there says
nothing.
`counts` answers only a request that names it: the raw number of retained
rows up to the watermark of each named transition, by job and transition.
`counts_covered` and `counts_gaps` are the coverage of that whole range,
`floor` to the watermark, so a client sees what the counts leave out. They
are row counts, not a viewer's refusal total: that total groups scheduler
starts by job, run and status class, and is built from the filtered rows.

`history` identifies the store's history since the engine last started. It is
null when the store holds no history; an engine serves no such page, since a start
that cannot begin a history makes the verb decline.
A restored copy of a root forgets the histories it never saw. When the
request names a history, `continuous_through` is the last seq at which that
history and the store's agree: the watermark for the current one, the seq
before the next start for an earlier one, and 0 for one the store never
had. A client keeps the rows it holds up to that seq and reads again past
it.

**What the terminal UI checks.** The terminal UI checks an answer against the
schema of the fields it reads: each is present where this section says it always
is and has its type, an entry has its fields with their types, a key is a pair of
integers, `at` is a naive UTC timestamp, and a refusal's `code` and `error` are
strings. It refuses a malformed answer whole, with a diagnostic naming the verb,
the field's path, what was expected and what came, and trusts the engine for the
rest: relations between fields and against the request are the engine's to keep.
It ignores fields it does not know (DL-217) and never checks an answer against the
store (DL-541). `dsl41 query transitions` passes an answer through. A line that is
no JSON object is a decode failure of the client (§1, `ControlClientError`).

`dsl41 query transitions` sends `--job`, `--transition`, `--limit` (50 by
default), `--cursor SEQ:N` and `--forward`, newest first unless
`--forward`; it refuses `--since`, `--name` and the other queries' options
by name, and the other queries refuse its options.

### `history`

A job's past runs, one page at a time (DL-540, runner-design §7). It is a
`read`-tier query, read as `transitions` is: on a thread and a read-only
connection of their own for a run root, in one read transaction, bounded by
the watermark taken when the request is routed, and stopped by shutdown in
the same way. Nothing it answers is read by any decision, and it writes
nothing.

Request fields:

- `job`: the job, a string. Required. A job the store holds no run of,
  one absent from the current catalog included, answers `ok: true` with an
  empty page: a removed job can still have past runs.
- `cursor`: null or a run number from 0 to 2^63 - 1. A page holds the runs
  below it, newest first. Null starts at the newest.
- `limit`: a positive integer, 20 by default, cut to 200. It counts run
  openings.
- `history`: the `history` an earlier answer carried.

A malformed field answers `invalid_argument` naming it. A run with no store
answers `no_journal`. While `transitions` declines for the run, `history`
answers `transitions_unavailable` with the same reason. While the start
could not settle the history index (`status` shows `history_unavailable`),
it answers `history_unavailable` with that reason. So does a page that shows one run
number twice, naming the number, and a page whose run, or the opening
above it, opened under a configuration rev the store holds no row for,
naming the rev; no other configuration stands in for it. So does a page
whose fold finds no opening entry with a rev for a run the index names,
naming the run (DL-555). An answer that cannot hold one run or window
within the byte cap, such as one for a job whose name alone passes it,
answers `invalid_argument`.

```json
{"ok": true, "job": "j",
 "runs": [{"row": {"job": "j", "run_number": 3, "status": "SUCCESS", "…": "…"},
           "attempts": [{"ordinal": 1, "attempt": "…", "dispatched_at": "…",
                         "rev": 2, "after": null, "spool": "…",
                         "log_out": "…", "log_err": "…",
                         "outcome": {"kind": "natural", "exit_code": 0,
                                     "ended_at": "…", "ladder": null,
                                     "dropped": null}}],
           "attempts_cut": false}],
 "incomplete": [], "next": 3, "more": true,
 "full_from": {"seq": 41, "at": "2026-07-01T08:00:00"},
 "watermark": 90, "as_of": "2026-07-01T09:12:00",
 "history": "5f0c…", "continuous_through": 90,
 "earlier": null,
 "baseline_id": "…", "applied_index": 17}
```

`row` is the run row of `dsl41 runs` (runner-design §7 **Run history**) with
no spool, so its `clock_source` is `journal`, and without the
`definition_unknown` field of `runs`. `attempts` are the run's
dispatches in order, each with its own rev and the outcome its `outcome`
record holds, or null for none recorded; no environment is shown. A
stop's record keeps the command's own end inside `observed`, and its
`exit_code` is the attempt's exit code when the record has none of its
own. `ladder` is always null: the engine runs no stop ladder (DL-576).
`dropped` lists the wrapper's time fields the spool reader dropped, or is
null. With `ended_at` in it, the attempt's `ended_at` is the journal's time
for a completion and null for an interruption (DL-582). A recorded outcome
whose stored end does not read as a timestamp convertible to UTC shows `ended_at` null
(DL-585). A run
shows at most its 50 newest attempts, and `attempts_cut` says some were left
out.

**Where full rows start.** `full_from` is the first seq, and its record's
time, of the interval the history index covers up to the watermark. Only
runs that opened there or later have rows. Nothing is joined across a gap:
after a stretch an earlier build wrote, full rows start where this build
took over again. `full_from` is null when no covered interval reaches the
watermark.

**Paging.** `next` is the cursor that goes on: the lowest run number the
page holds, or the request's cursor when it holds none. `more` says whether
to ask again. A run that opened and was never dispatched, such as a leaf an
ON_NOEXEC bypass ended, has no row, but the cursor passes it. A page holds
whole admissions: a STATUS input with no run number belongs to it when its
seq is above the oldest opening's and at or below the seq of the opening
above the page, and its decision, the next record of its transaction, comes
with it. So the page reads the job's records with no run up to one seq past
that opening. Each request reads at most 20000 rows of evidence (trace
entries and records), each row it reads counted, so a page may hold fewer
runs than `limit`, with `more` true. A run whose evidence
alone passes that bound is listed in `incomplete`, with no row, and the
cursor passes it. The whole encoded answer is at most 1 MiB: past that, the
oldest runs and windows are left out first, with `more` true, and a single
run or window that passes it alone is listed in `incomplete`. An answer
with `more` true always holds a run, a window or an `incomplete` number
below the request's cursor, so `next` moves.

**Earlier.** `earlier` is null while full rows remain below the page. Once
they are all read, it holds `snapshot_seq`, the seq of the snapshot the
engine restarted from (null when it restarted from none), `windows`, the run
windows that snapshot recorded for the job with a run number below the job's
first full row, as recorded and newest first, and `missing`. Windows are not
rows: they carry no exit code and no attempts, and an open one is not
continued. Runs that opened after that snapshot and before `full_from` are
in neither list; `missing` names those seqs, `[low, high]`, or is null when
there are none. A record the history index does not hold, one an earlier
build appended in a gap, is not read, even when it names a run that opened
after the gap; a record the index holds is read wherever it sits, as the
offline fold reads it. Windows share `limit`, `next` and `more` with the rows.

**What a row promises.** A run that opened at or after `full_from` has the
row the offline fold gives over the whole journal with its replayed trace
and no spool, with one exception: a STATUS with no run number, admitted
after the next run opened (a greater seq) at a time no later than that
opening and before that run's dispatch, when the two runs are on different
pages. The whole fold gives it to the earlier run by time, and the earlier
run's page does not hold it. When both runs are on one page, the query reads
it as the whole fold does. A page's trace runs through the entry of the
opening above it, so the fold sees when the next run began, and a STATUS
admitted in the transaction that opened it reads alike in both. On a pruned
store, the offline fold calls a run that began before its snapshot `partial`
where this query calls it `full`.

`watermark` and `as_of`, the time the records reached then, come from the
moment the request is routed; the rows come from the read. `history` and
`continuous_through` are as in `transitions`.

`dsl41 query history --job J` sends `--limit` and `--cursor RUN`, a run
number; it refuses `--since`, `--name`, `--transition` and `--forward` by name.

### `explain <job>`

`{"ok": true, "job", "condition": <source>|null, "satisfied": bool|null,
"atoms": [{atom, true, actual?, …}], "as_of", "wake", "attempt",
"disposition", "gates", "capacity"?, "dispatch"?, "recovering"?,
"watching"?, "schedule_halt"?}`.
`actual` appears for global atoms and
carries the effective value (null = never set), because atom truth alone
hides why (DL-66). A job with no condition answers `condition: null`,
`satisfied: true`, `atoms: []`.

For a job with a condition and an outstanding start or decision fault,
`satisfied` is null and `atoms` is empty. The condition was not evaluated.
For other jobs, truth comes from the oracle itself (ice bypass, lookback, instances),
never from a second evaluator.

Each atom also carries its identity (DL-534): `job`, the key it names
(null for a global); `kind` (`status`, `exitcode`, `global`);
`lookback`, its token or null; `guard`, true only for a local,
unqualified `n()`; `self`; `undefined`, a local name the catalog does not
define; `external`, another instance's job. An undefined or external
name is no catalog target. When evaluated, `satisfied` reports the condition's own truth,
so a false atom inside a satisfied OR is no blocker.

The answer then says why the job has not started, as three separate
answers (DL-534). These fields are additive in dialect 5 (DL-217).

- `as_of`: the instant the answer is computed for, in the `status_at`
  format. It is the oracle's last input's instant, so on a quiet engine
  it lags the wall clock. A client must show `as_of` with the answer.
  Before the first input it is the engine's present instant, read on a
  copy, so the oracle does not advance.
- `wake`: a list of `{kind, text, job, at}`, what makes a start attempt.
  `tick` is the next tick the scheduler holds for the job, named even
  when the applied definition no longer has a schedule, since an owed
  tick still fires; `at: null` ("none scheduled") marks a dated job with
  no tick, such as one whose only time attribute is a run window.
  `deferred` is a pending run_window-deferred start. `condition`: a job
  or global the condition names is updated while the condition is true;
  a repeated update to the same value counts. `box` names the box whose
  start makes one. A waiter has `scan` alone. `operator` appears when
  nothing else would make an attempt.
- `attempt` and `disposition`: what the oracle would do now with one
  named attempt. `attempt: "start"` is a hypothetical ordinary start, such as
  a condition wake or an eligible hold release (SEM-21, DL-599). Its disposition is
  `admit`, `queue`,
  `bypass` (noexec: it completes without running), `defer` (the gate's
  `at` is the next opening), `skip`, or `ignored`. The unarmed date gate
  stops this attempt; a STARTJOB, a scheduled tick's or an operator's,
  passes it.
- A QUE_WAIT job has `attempt: "readmit"`: a full queue scan's
  readmission of this waiter tried alone now. Its disposition is `fits`
  (it fits and passes its recheck), `short` (it does not fit), `held`,
  `cancel` (its box stopped) or `leave` (it fits and its queued recheck
  fails). A scan decides, and it tries the waiters ahead first, so a
  waiter that `fits` alone can stay queued behind them; `capacity.ahead`
  names them.
- A STARTING or RUNNING job has `attempt: null` and
  `disposition: "running"`; a running file watch adds `watching`, as
  `status` serves it.
- A halted job adds the `schedule_halt` object from `status` and has no
  start wakes. A halted job outside STARTING or RUNNING has
  `attempt: null` and `disposition: "halted"`.
- `gates`: the chart's tests in the chart's order, each
  `{kind, state, text, job, at}`. For a start the kinds are `ice`,
  `hold`, `date`, `box`, `condition`, `window`, `noexec` and `capacity`;
  for a readmission `box`, `hold`, `capacity` and `recheck`. `state` is
  `deciding` for the gate that decides, `open` for each gate before it
  that applies to the job, and `context` for each later gate that would
  also stop the attempt. The decision never reaches a context gate. A
  `box` gate names the box as `job`; so does a `noexec` gate whose
  ON_NOEXEC is a box's.
- `capacity`, the pool's test of the job alone now, part by part. It is
  absent for a STARTING or RUNNING job. A waiter always has it; a job
  with a start attempt has it when the job has a demand or the pool
  would refuse it. `{admissible, blockers, short}`: `blockers` holds
  each higher-priority waiter that blocks the job, `{job, kind}` with
  `kind` `resource` or `load`. `short` holds each tested bucket with no
  room: `{bucket, capacity, demand, used, short, spent, holders}`, where
  `holders` is each job holding units of it, `{job, units}`. A short
  bucket may have no holder: its units are spent, or its threshold is
  below the demand. Units a terminal job kept are held by it. A waiter's
  answer adds `ahead`, the waiters the scan tries before it (priority,
  then enqueue order, then name) that request a bucket it needs, each
  `{job, buckets}`, and `text`, which says a scan decides and earlier
  waiters go first.
- `dispatch`, present only while a start the oracle decided for the
  job's current run waits for the engine: `{run_number, kind, wait,
  attempt, token, removes}`. `kind` is `start` or `replacement`. `wait`
  is `drain`, `cleanup` (an attempt of the job has not settled, its
  wrapper not yet exited, named as `attempt`) or `update` (its filter
  holds the job; `token` names it,
  and `removes` says whether its plan removes the job). A job's own
  running attempt is no such wait.
  A `replacement` waits only for the `drain`: live, a replacement is
  dispatched with its plan, and only a start waits for a `cleanup` or an
  `update` (DL-576).
- `recovering`, present only while a restart's recovery has not ended:
  a sentence saying so. A start can then be owed with no record of it
  yet (DL-102), so the answer makes no dispatch claim and has no
  `dispatch`.

The read is synchronous, between feeds. It feeds nothing, pops no
scheduler tick, polls no file and creates no row, and no decided state
changes. It may fill the oracle's timezone and calendar caches, memos of
name resolution. Separate requests can see different instants; the
read header identifies each.

### `spec <job>`

`{"ok": true, "job", "job_type", "box_name", "jil": <text>|null}`: the
preserve-rendered, post-placeholder JIL block **this run loaded**, not
the template on disk (DL-64). `jil: null` when the server was started
without source texts (embedders), or when the restart's scanner cannot read
the captured JIL (DL-468). The latter does not stop the stored estate.

### `deps <job>`

`{"ok": true, "job", "upstream": [...], "upstream_atoms": [...],
"globals": [...], "downstream": [...], "box_name", "members": [...]}`
(DL-65, the blast-radius view).
`upstream`/`globals` are split by **atom type**, never by sniffing key
strings, because a job legally named `g:x` (DL-39 escapes) would
otherwise collide with global `x`. `downstream` comes from the oracle's
edge-trigger index, which is keyed by those strings. It therefore does
inherit the collision for such a name; this is a limit, not a guard.
Condition edges are not the whole blast radius of a box, so containment
is served alongside: `box_name` upward, `members` downward.

`upstream_atoms` lists the condition's atoms in source order with the
identity fields `explain` gives them, without their truth (DL-534). It
is additive in dialect 5; the other lists are unchanged.

### `timers`

`{"ok": true, "timers": [{due, job, kind, detail?}]}`: every pending
oracle timer plus each scheduled job's next calendar tick, due-ordered
(DL-65). `due` is **nullable** (DL-68). Live filewatches join as trailing
rows with `due: null` and a `detail` string, because they fire on a file,
not a clock.

### `plan`

`{"ok": true, "waves": [[...]]}`: wave-by-wave topological batches over
the AND-success skeleton. It refuses with `ok: false`, naming the cycle,
when the skeleton is cyclic. Cycles are legal AutoSys (DL-13), so this is
a query refusal, not a run refusal.

### `global <name>` / `globals <names>`

`{"ok": true, "globals": {<name>: {"present": bool, "value": <string>|null,
"state_rev": int}}}`: the read a `SET_GLOBAL` precondition is composed
from (§3). Named entities only. An unset name
is **answered**, at revision `0`, rather than omitted: absence you cannot
name is absence you cannot lock against, and `0` is exactly what a
conditional create conditions on. Neither verb inserts a row.

A map of every global would not do instead. It can report what exists,
never that a particular name does not.

## 5. Streaming verb: subscribe

`{"cmd": "subscribe", "v": 5, "since": <int>?}`. A subscription **owns
its connection** until hangup, so a client opens a separate connection
for it.

The server answers `{"ok": true, "subscribed": true, "since": <int>}`,
then streams the store's wire records (`docs/runner-design.md` §7 record kinds) as
raw lines. The ack's `since` is the stream's cursor (DL-267): the
request's `since` when it named one, otherwise the admission frontier
sampled for the seam below. Every seq'd record the stream owes is above
it. It is an additive answer field, which clients may ignore
(`docs/protocol-evolution.md` §1, DL-217). A run with no store is
refused with `{"ok": false, "code": "no_journal", "error": "this run has
no journal"}`.

Delivery guarantees:

- seq'd records (`input`, `advance`) are **exactly once** across
  the backfill/live seam. The seam is sampled *before* the ack is
  written. Otherwise a record appended during the send would be skipped
  as "covered" though it was never backfilled.
- every other record kind carries no `seq` and is **at-least-once**
  inside the backfill race window. These are `dispatch`, `drop` and
  `decision` on the live stream, plus `segment` on configuration
  application (DL-432). A backfill can also carry `preflight`.
  `decision` carries its admission index under
  `index` rather than `seq` for this reason: two records sharing one
  cursor value would leave the second undeliverable to a resuming
  subscriber (DL-89).
- `since` cuts positionally: everything after the last record whose seq
  is at or below it.

A scheduler input retains its trusted `schedule` facts. A tick names its original
due instant, occurrence token and observed job revision. A RESUME names the
opening, admission bound and downtime floor. The record's `at` is the admitted
stamp in both cases. A decision or a configuration segment can add
`schedule_settlements` with a job, reason, count and first and last slot (DL-591).
An acknowledged repeat kill carries its `stop_noop` receipt on its decision.
A trusted protected run can name an already recorded terminal interpretation
and its effective ordering instant. A deadline at or before that instant
keeps its ordinary precedence (DL-593).

The stream carries `decision` records (DL-118). One line carries the
decision and its revisions; there is no separate `result` record. The
seam keys on the presence of `seq`, not on a record name, so `decision`
has the at-least-once guarantee.

**The backfill reads the store** (DL-135, DL-424). An estate's records
live in its run root's store, `engine.db`, in seq order. The backfill
reads every retained record after the cursor and delivers them oldest
first. `since` is an index, the cut is positional, and the seam keys on
the presence of `seq`, so the exactly-once and at-least-once guarantees
above hold over the whole retained store.

**The `segment` record** is the configuration the engine
applied (DL-428): `{"rec": "segment", "rev", "at", "catalog_hash",
"runtime_hash", "state_machine_version", "baseline_id",
"clock_domain"}`. `rev` is the configuration rev.
An update's segment may add `woken`, a sorted list of the members its
application owes one start attempt, present only when the list is not
empty (DL-564), and `seeded`, a sorted list of the globals its application
sets to their declared values, present only when not empty (DL-579). Each
is additive: a client that does not read it keeps
working.
A segment carries none of the period fields DL-428 retires:
`segment_no`, `estate_id`, `period_id`, `catalog_hash_version`,
`source_bundle_hash`, `first_index`, `opens_from_seal`, `reclaimed` and
`trust_unaudited`.

An update's application is a new configuration rev (DL-432), and the stream carries
its `segment`, in the same shape, where the engine applied it: the
records before it ran under the rev before. A `job_stop` line projects the
first-stop eligibility boundary from an update intent or an already committed
outcome and follow-up plan. It carries `waiting` and `owners`. The owners give
the job, run, attempt, phase and original stop cause. It has no admission index.
It reuses the order and commit of the record that owns the boundary (DL-593).
Each `dispatch` carries
`rev`, the configuration rev that attempt was dispatched under: the
attempt's own, so a run's replacement after an update names the next rev.
A run's rev is the rev in force where the run opened. Off the wire, beside
the run history DL-428's snapshot keeps, each retained run carries it as
`rev`, required: a snapshot whose retained run lacks it does not read, and
the store must use the binary's state version. `dsl41 runs` reads every run under that rev and
never under a dispatch's. `runs` takes a run's window, rev included, from the
history index and the stored transitions where they cover its opening, as
`history` does, and from the replay and the snapshot elsewhere. A run whose
opening rev none of them holds is read under none: its row is marked
`definition_unknown` and `runs` names it on standard error (DL-555).

**Attempt and recovery fields** (DL-426), each additive, so a client that
does not read them keeps working (§2):

- `dispatch` carries `after` on a replacement attempt: the cause of the
  stop the attempt it replaces took (`engine_stop`, `lifeline`,
  `unobservable`, …), or `exit N` for a retried failing code N (DL-485).
  A run's first attempt has none.
- An `unobservable` outcome (DL-433) carries
  cause `engine_death` when the engine that ran the attempt died and no
  record came, and the attempt took no stop first; a replacement of it
  carries `"after": "engine_death"`. It carries cause `quarantined`, with
  the reason and the pids found in its record's `note`, when a restart
  could not trust the attempt's records: a spool record naming another
  run id, or a spool or record that cannot be read. Its plan is the
  interruption rule's with `hold` forced wherever the rule would rerun or
  hold, whatever the job's marking; where the oracle already ended the run
  or the job left the catalog, the plan is `none` and the evidence stays
  in the outcome record. The outcome closes the attempt as any outcome
  does. A failed reading of what is left is never a quarantine: the
  record decides the outcome. A restart neither awaits nor
  watches a previous engine's wrapper: a record that lands after the
  attempt's observation cannot revise the journal's outcome or the
  follow-up; offline history can still read its end time.
- An engine-made `input` that holds an interrupted attempt is a `STATUS`
  whose payload is `{"job", "run_number", "status": "FAILURE", "cause":
  "interrupted", "hold": true}`: one oracle transition sets the job's
  hold with its FAILURE (DL-424). No wire door accepts `hold`.
- A snapshot carries `evidence`: per held job, the interrupted attempt
  the `status` row shows as `interrupted` until the job's next start.
- The `status` rows' `attempt` and `interrupted` blocks are §4's.
- The store's `draining`, `clean_shutdown` and `unclean_shutdown` engine
  records carry `unsettled`, the run ids of the attempts the engine left
  unsettled, and `stops`, a map from each of those run ids to the cause of
  the stop it was taking: `engine_stop`, `update_stop` or `oracle_kill`.
  In `draining` the map names only the attempts already taking a stop;
  the rest take the drain's `engine_stop`. In a shutdown record an
  attempt taking no stop maps to null. Both are absent when nothing was
  unsettled. The first stop an attempt took is its cause, and a shutdown
  record's map is the engine's last word; the restart adopts the attempt
  with it (DL-426).
- A `follow_up` record is a plan (`"event": "plan"`) or a plan step's
  completion (`"event": "done"`, with `step` and `seq`). Neither record is
  on the stream (DL-426).

**A cursor below the earliest retained record gets a gap marker.** The
server sends one line, `{"gap": true, "earliest_retained": <index>}`,
before the backfill, and then backfills everything it has.
`earliest_retained` is the first index the store still holds: the first
retained input's, or, when retention has pruned every input, the index
after the last one the latest snapshot covers. Retention is the
reachable case: the store prunes its oldest records behind a snapshot
once they leave the retention window. So a subscriber resuming below
what is left cannot be given what it asked for, and is told so. The rule
is exact: a marker goes out when the store's oldest records were pruned
**and** `max(since, 0) < earliest_retained - 1`. A cursor at
`earliest_retained - 1` is contiguous with what the store holds and gets
none. One below it is missing a record and gets one. A negative cursor
reads as 0. So on a store that still retains from index 1 no cursor is
ever a gap, but on a pruned store `since: 0` is one. A client that does
not read the marker sees a record it does not recognise and skips it, as
it does with any record kind it has no case for. The marker is a
stream marker and carries no read header (§2). PR-03's lineage proof
resolves to DL-424.

**The backfill can refuse on the stream** (DL-135). It reads records
this subscription did not see appended, so it can meet one it cannot
read: a corrupt row, or a record kind this binary does not know. Any
such failure is
`{"ok": false, "code": "backfill_refused", "error": …}` sent *after* the
ack, and then a hangup. It is never a hangup with no answer, and never a
stream that silently skips the records it could not read. Retention
bounds the read.

**A subscriber that stops reading is removed** (DL-267). Each
subscription has a backlog: the live records appended for it and not yet
written to its socket, counted in the bytes of their stream lines. The
budget is `4 × LINE_LIMIT`, 64 MiB (`SUBSCRIBER_BACKLOG_BYTES`). It is
three request lines for an input record, because the input carries the
request's payload and the stream escapes every non-ASCII character, plus
one request line for the largest decision a bundled client can read.
Both bundled readers, `ControlClient.subscribe` and `subscribe_lines`
(which the CLI uses), read stream lines up to the same bound. So every
record that fits the budget is one they can read.

A record enters an empty backlog. Otherwise it enters only if the backlog
plus the record stays within the budget. So a reading subscriber whose
backlog is empty is not removed by one admitted command whose records fit
the budget, and one record larger than the budget delays a subscriber and
does not remove it. A larger burst removes even a subscriber that was
keeping up: the engine applies queued commands without yielding
([runner-design §4](runner-design.md#4-engine-loop--single-writer)), so its handler cannot drain between
them. That client resumes from its cursor (§6) and loses nothing. A
refused record removes the subscription:

- the store writer drops the backlog and removes the subscription, after
  every other subscription has the record;
- the server then cancels the handler and aborts the transport at once,
  and reports the reason on its stderr, best effort;
- the store append has already succeeded. Nothing from the removal, an
  owner that raises or a stderr that cannot be written included, reaches
  the append, the engine loop or any other subscription. A statechart
  error is the one exception: it stops the engine with exit 7;
- the stream ends with EOF, perhaps after a torn last line. It never
  continues past a missing record. It carries no terminal line: EOF and
  the §6 cursor are the signal, and the peer that stopped reading could
  not receive a line anyway.

A subscription's queued backlog is at most the budget or one record,
whichever is larger, plus one record in the transport beyond its
high-water mark. The budget counts encoded bytes. The queued records are
shared Python objects and take more memory than that.

A stream line past `SUBSCRIBER_BACKLOG_BYTES` is unreadable to the
bundled clients, and resubscribing at the same cursor meets it again.
They raise a distinct error, `StreamLineTooLong`, and the CLI names no
`--since` for it.

**The backfill phase is outside the budget.** A subscription with `since`
holds the backfill records it has read and not yet sent: the retained
records after the cursor. Retention bounds it, not the budget, and each
subscription reads its own copy. Each record is
released once it is sent, and the phase holds nothing once the live
stream starts. Live records queue against the budget meanwhile, so a
client that stalls inside its backfill is removed there like any other.

**How the server ends a connection** (DL-267). This covers every
connection on the control socket, request/response and `subscribe`
alike. An overflow or an access revocation (`docs/access-model.md` §7)
aborts the connection at once and discards its unsent bytes. Every other
end the server makes closes the connection and gives the peer
`HANGUP_GRACE_S`, 2 s, to take the unsent bytes; then it aborts. These
ends are a shutdown, the end of a request/response connection after the
client's EOF, and a stream that ends on a refusal. So a reading client
still receives an answer already queued when the engine shuts down, and
a peer that stopped reading delays a shutdown by at most the grace. A
close alone would wait until the peer read, for as long as it stayed
stalled.

There is no second durable feed. A removed client reconnects with a
cursor (§6), and the backfill, the seam and the gap marker above give it
what it missed.

## 6. Client obligations

- A person-aware `ControlClient` wraps every request and subscription, including
  after reconnect. Synchronous transports do not wrap (DL-499).
- Any transport error must drop the connection. Reusing a connection
  after a **cancelled** exchange hands the unread response line to the
  next request and offsets every reply after it (DL-46). `ControlClient`
  drops on `OSError` and on any `BaseException`, `CancelledError`
  included.
- A failure after a write was attempted is `delivered` (§2, DL-216). Both
  clients serialize the request before they touch the connection, so an
  unencodable request is the caller's error and never a transport
  outcome.
- Open every connection with an explicit `LINE_LIMIT`; the default
  readline buffer fails on real estates. A `subscribe` connection reads
  its record lines up to the §5 budget, `4 × LINE_LIMIT`, because an
  escaped input record can be three times a request line (DL-267).
- A torn line in a `subscribe` stream is skippable: records are a wake-up
  signal, and the store on disk is the truth. `ControlClient` skips a line
  it cannot parse. `dsl41 query subscribe` instead treats a torn line as
  the end of the stream and exits 2, as below (DL-267).
- A `subscribe` stream can end at the engine: EOF, a torn last line, or
  an `{"ok": false}` line (§5). `subscribe_lines` raises
  `ControlClientError` with that line's `error`, or a fallback text when
  the line has none. `ControlClient.subscribe`
  yields the line to its caller as it yields a record, and then ends at
  the hangup. A client that must not miss records
  reconnects with a cursor (DL-267): the last `seq` it read or, when it
  read none, the ack's `since`. `seq`'d records then arrive exactly once
  across the two connections. Records without a `seq` after that cursor
  may arrive twice. `dsl41 query subscribe` exits 2 when the engine ends
  its stream, and names the exact `--since` on stderr: the last `seq` it
  printed, or the ack's `since`. Its records are on stdout, so a
  monitoring wrapper restarts it with that `--since`. The TUI reconnects
  after one second and repolls; it needs no cursor.

## 7. Known gaps (recorded, not fixed — DL-78)

Items 2 and 3 are limits of the frozen protocol. Items 1 and 4 are not
gaps: each names the rule that covers it, and keeps its number for
citations. Adding a second host or a non-local controller has to address
each open item (`docs/decision-log.md` DL-78).

1. **Version handshake.** Every request names v5 (§2; DL-90,
   DL-118, DL-498).
2. **No authentication or authorization — on an estate with no access
   map.** There the socket's `0600` mode plus filesystem ownership is the
   entire access-control model. Any process running as the invoking user
   has full `sendevent` authority. That is why the envelope's actor field
   is named `claimed_actor`: the log records an assertion.
   The perimeter stamps the authenticated principal only on an estate
   with an access map ([access-model §5](access-model.md#5-the-enforcement-point), DL-146).
   **An estate with an access map is outside this gap (DL-146).**
   `docs/access-model.md` gives it authorization and *local*
   authentication: kernel peer credentials, one principal→tier map, a
   closed verb table (access-model §10) gated in `_handle`, and denials answered in the
   `refused` vocabulary, with attempted receipts in a perimeter journal.
   The inner envelope does not change. An authorized `as` states a person for
   one request (access-model §9, DL-499). The site proxy authenticates the browser.
3. **Unix-domain only.** There is no network transport, so the
   single-engine guarantee rests on a local `flock` (§2, DL-100).
   A non-local controller would need both a transport and a replacement
   for that guarantee.
4. **Error codes.** Every `ok: false` answer carries a stable `code`
   beside the prose `error`, except a retry answered from a stored
   decision that holds no code (§2, DL-272).
