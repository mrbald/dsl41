# Access model — three tiers at the perimeter

For architects tracing control-plane identity, authorization and policy reload.
The architect track under [Documents](../README.md#documents) supplies the wider design.
Deployment procedures are in [deploy.md](deploy.md).

Status: **frozen (DL-231).** Design DL-146; rules from DL-147, DL-148,
DL-149, DL-150, DL-151, DL-152, DL-158, DL-256, DL-272, DL-275, DL-311,
DL-314, DL-421, DL-422, DL-423, DL-496, DL-498 and DL-499. This
document is the design of record for `runner_access.py`, the control-plane
gate and the served web TUI. A change to a frozen item requires a
decision-log entry, as in `docs/control-protocol.md`. The authentication
half of the web session (§9) uses a site lookup and an authenticating proxy (DL-499).

`docs/runner-design.md` §1 and §12 leave access control to this document.
This document closes the authorization half of control-protocol §7 gap 2.
Local peers use kernel credentials. The engine's own account may state a person for one request (§9).

## 0. The problem

Without an access map, the control socket's `0600` mode is the whole
access-control model (control-protocol §7 gap 2). Any process that runs as
the invoking user has full `sendevent` authority. The envelope's actor
field is named `claimed_actor` because it is a claim. It is a note in the
log, never an authorization. Operators need three grades of access: look,
operate and administer.

## 1. The model

There are three tiers, strictly nested: **read < ops < adm**. They are one
enum, not a flag matrix.

- **read**: ordinary query verbs, the store stream (DL-428) and the observer TUI.
  Read discloses data; it is not harmless. `spec` shows job commands,
  `globals` shows runtime values, `subscribe` streams the store's wire
  records (control-protocol §5), and job logs can hold credentials. Grant it
  deliberately.
- **ops**: read, plus every
  `sendevent` verb, `reread` and `update` (DL-463, DL-567). Ops is destructive
  by design: `FORCE_STARTJOB` and `CHANGE_STATUS` are in it (DL-146). There is no fourth
  "break-glass" tier and no per-verb deny overlay. Either would be a
  second policy axis and a sparse flag matrix. Break-glass is a receipt
  category (§6), not an authorization dimension.
- **adm**: ops, plus `engine_stop` (DL-429).
  Configuration files and retention settings also require filesystem
  authority (§2). A socket tier does not grant filesystem access.

The `catalog` query has two environment projections (DL-447).
READ gets `job_env` names only and no inherited names. OPS/ADM get the
complete runtime environment view. Engine-owned reread does not fetch it from a client (DL-463).
The gate supplies authenticated authority to the response projection.
Claimed actors and request fields supply no authority.
Redaction removes values; it never substitutes empty strings.
OPS `reread` compiles the configured inputs under the engine identity (DL-463, DL-567).

DL-427 defines update admission; DL-424 rules the excluded anchor, prune and reclaim surfaces.

A **principal** is `(realm, name, groups)`. The realm names the identity
source: `os` for a peer the kernel authenticates, `app` for a person
stated by the engine's own account in an `as` wrapper (§9, DL-499). Realms keep a web user named `root` from ever
matching the OS user `root`.

## 2. The boundary

Guarded: the control socket (`control.sock`) and the served web TUI.

Not guarded, by ruling:

- **A local CLI with filesystem access to the estate root is adm by
  definition.** Anyone who can read the store and write the spool needs no
  socket. The CLI verb tables below are therefore *semantic* tiers: they
  say what a verb means, and they enforce nothing. The exemption covers
  the filesystem path only. A CLI request that arrives through
  `control.sock` passes the same gate as every other client (§5). The
  gate uses the peer credential and, for an authorized `as`, its stated person (§9).
- The supervisor socket and its access rules are retired (DL-424).
- The DL-412 and DL-421 release-service door resolves to DL-424.

Service management and filesystem grants are OS responsibilities.
The main config selects the access-map path at engine startup (DL-437).
Its path is a host setting; changing it requires a restart. Reloading
the contents at that path follows §7.

## 3. Local authentication: kernel peer credentials

At connection accept, the engine reads the peer's credentials from the
kernel: `SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS. One reader,
`runner_access.peer_credentials`, gives a socket peer's pid and uid. The gate
takes the uid through `runner_access.peer_uid` and needs no pid.
`dsl41 engine stop --wait` takes the engine's pid from the same reader on its
side of the connection (DL-496). The gate adds the following:

- It maps the uid to a passwd name, then to groups through
  `getgrouplist`, on both platforms. macOS's `xucred.cr_groups` truncates
  at 16 groups, and NSS is the source of the map's `group:` names. A
  failed credential read, a uid with no passwd entry, or a `getgrouplist`
  error is a refusal, never an unexplained EOF. The refusal carries code
  `peer_unauthenticated` (DL-272). One narrowing is deliberate: a gid with
  no group name is dropped from the group set, not refused. A nameless
  gid can match no named `group:` row.
- The OS principal is fixed at accept time for the life of the connection.
  An authorized `as` uses its person for one request only (§9, DL-499).
  The next plain request uses the OS principal. A change to OS groups takes effect on reconnect;
  that is an administrative fact, not a reload defect (§7).
- **No credential: the connection is refused** when access control is
  configured, with the same code `peer_unauthenticated`. The gate fails
  closed.

`claimed_actor` stays a wire field but carries no authority. When access
is configured, the server **overwrites** the actor with the canonical
spelling (`os/<name>` or `app/<user>` for an authorized `as`) before anything is fingerprinted or
logged. Mutation fingerprints contain the actor (control-protocol §3),
so the fingerprint carries *identity*, never
*tier*. A role-map edit changes no fingerprint, so an admitted retry still
matches its original attempt. Admission is a separate question. Every
request, a retry included, is decided under the current policy (§5, §7).
A principal whose tier drops below the command's required tier is denied
before the retry route. A different authenticated principal changes the
fingerprint and gets `request_id_reused` while the id is retained.
When access is not configured, the claim passes through untouched, byte
for byte. Arming or disarming access between a mutation and its retry can
change the actor spelling and cause the same collision. Retry lifetime
is control-protocol §3's retention rule (DL-428).
The seal-fingerprint rule resolves to DL-424.

## 4. The role map

The role map is one file, in strict TOML, with one predefined resolver. It
is the single mapping seam: every identity source ends here.

```toml
format_version = 1
unmapped = "deny"              # "read" is the only other legal value
socket_group = "dsl41-control" # optional: the OS group that may reach
                               # the socket; absent = owner-only armed
                               # mode (ss8)

[[binding]]
subject = "group:os/dsl41-observers"
tier = "read"

[[binding]]
subject = "user:os/alice"
tier = "adm"
```

Resolution, in order:

1. An exact `user:` row wins over every group row.
2. Otherwise the highest tier among the matching `group:` rows wins.
3. Otherwise `unmapped` applies. `unmapped = "deny"` is the default.
   `unmapped = "read"` is the one legal relaxation, and it discloses data
   (§1). This section is the document of record for that choice.

Validation refuses each of these: a duplicate subject, an unknown field,
an unknown tier, a wildcard, a subject without a realm, a `format_version`
that is not the integer 1, an `unmapped` other than deny or read, a
`socket_group` that is not a non-empty string, a `binding` that is not an
array, a row that does not hold exactly `subject` and `tier`, a map over
the loader's 1 MiB ceiling (DL-149), and a `socket_group` this host does
not know. The loader resolves the named group to a gid and carries the
gid on the loaded policy. So the group is looked up exactly once, and an
unusable group refuses like any other unusable field (DL-152).

The loader opens the file without following symlinks. It opens it
non-blocking, so a FIFO refuses instead of stalling startup. It checks
four predicates. It checks the parent before the open, and the file on
the opened descriptor:

- The file is a regular file owned by the engine's own effective uid. Any
  other owner is refused, root included. The map speaks for this engine,
  so this engine must own it. A root engine owns its map as uid 0.
- The file is not group- or other-writable. The owner-write bit itself is
  not required.
- The parent is not a symlink, and it is owned by root or by the engine's
  own uid. Path resolution at open enforces that the parent is a
  directory.
- The parent is not group- or other-writable. Otherwise an ops-tier user
  could swap the map by renaming another file over it.

One residual is named. The loader does not walk the ancestors ABOVE the
parent. Place the map under a root-owned path, such as `/etc` or the
estate owner's home, and not under a world-writable tree. The map lives
outside the estate inputs: it is policy, not captured job configuration.

**Configured and absent are explicit states.** With no `access_map`
configured, the zero-config model stands: socket `0600`, owner-only, and
no change for such estates. With `access_map` configured and the file
missing, unreadable or invalid, **startup refuses**. On reload, the old
policy stays and the refused candidate gets a best-effort failure
receipt. Descriptor I/O errors and parser errors of every kind are
wrapped into the same refusal (DL-149), so every loader failure on
reload attempts a receipt. A configured path never falls back to owner-wide authority.

The preflight refusal writes nothing. Before the run root is claimed or
the store opened, the CLI runs the same loader that arming runs, read-only.
`socket_group` resolution is part of that load (DL-152). Arming validates
the map again after the root is claimed. A failure at that point still
refuses, but the claimed root and its store already exist. Such a failure
can come from the second validation, from perimeter journal recovery,
from the sync of the arming receipt, or from the group grant. The receipt
trail differs by failure:

- A failure of the second validation writes no receipt.
- An existing `perimeter.jsonl` that this engine cannot read refuses at
  recovery, before any new record. It does not restart the key series
  (§6).
- A failed receipt sync can leave no, partial or complete
  `policy_loaded` bytes, and no policy stands.
- A group-grant failure comes after the synced `policy_loaded` line, and
  no failure record follows that line. A `policy_loaded` line alone does
  not prove that the engine went on to serve under that policy.

The group grant is not transactional. A failure can leave some of the
children already re-moded, or the root re-grouped while still `0700`.
Startup then refuses without rolling anything back. The child pass
applies exact modes: `0700` for directories and `0600` for files. Group
and other bits never widen, but owner bits can change: a `0400` file
gains owner write. The pass follows a symlink child to its target,
wherever that points. Both are the owner's own artifacts, inside a root
that is `0700` until the grant.

## 5. The enforcement point

The gate sits in `ControlServer._handle`, before the `cmd` split. That is
the one place both `_respond` and `_subscribe` pass through. `subscribe`
owns its connection and skips `_respond`, for the same reason as the
version check (DL-90). Nothing reaches `Engine.submit` unauthorized. The
engine, the oracle and the store hold no authorization logic.

Two doors precede the gate, in this order. The line must decode to a JSON
object, and the request must name v5, the one version
[control-protocol §2](control-protocol.md#2-transport-and-framing-frozen) accepts (DL-498). A
malformed or wrong-version request is answered before classification. It
reaches neither the policy nor the perimeter journal.

Per request:

1. Start from the connection's fixed OS principal. After the version door,
   unwrap one authorized `as` and take its person (§9, DL-499).
   Wrapper refusals are headerless, carry `refused: true`, leave the connection
   open and write no receipt. The ordinary gate then sees only the inner request.
2. Take one immutable policy snapshot (§7) with its generation number.
3. Classify `cmd` against the closed table (§10). An unknown or unlisted
   `cmd` is denied. The verb inside `sendevent` is deliberately
   NOT a second classification axis. There is one gate, and the
   dispatcher owns verb validity (DL-145 defect 2). The verb appears in
   the receipt label only.
4. Compare the granted tier with the required tier.
5. Denied: write a perimeter receipt (§6) and answer `ok: false,
   refused: true, code: "access_denied"`, with prose naming the tier gap.
   A denial consumes no engine index and advances no engine time. The
   denial carries no read header, like every answer sent before routing:
   the malformed line, the version refusal and the credential refusal.
   The header is stamped only on the answer to a request that passed
   routing (control-protocol §2, DL-148, DL-424). A
   perimeter denial is sent before routing.
6. Admitted: stamp the authenticated principal and continue to the
   dispatcher unchanged.

The gate leaves the inner envelope and control dialect unchanged
(DL-146, DL-499). `as` is a request wrapper (§9). Refusals use the
`ok: false, refused: true` vocabulary.

## 6. Receipts: the perimeter journal

Access decisions never enter the engine store. A denial is not an engine
input, and replay must not see policy. The decisions go to a separate
append-only journal:

```text
<run_root>/perimeter.jsonl
```

Every record carries `rec` (the kind), its own `access_seq` (never the
engine index) and `at`. `at` is UTC wall time, ISO-8601 at seconds
precision. `at` orders nothing; `access_seq` is the order. The rest of
the schema depends on the kind:

- **Decision records**: `access_denied`, `privileged_admitted` and
  `stream_revoked`.
  - `privileged_admitted` is written for every admitted request that
    required ops or higher. It is the break-glass ledger. It records a
    pass through the perimeter only. The engine's own decision on that
    request is the store's to record. So a verb that the dispatcher then
    refuses still shows a perimeter admission here.
  - Fields: `realm`, `principal`, `action`, `required_tier`,
    `granted_tier`, `policy_generation` and `policy_digest`.
  - `principal` is the unqualified name; the realm is in `realm`.
  - `required_tier` is null for a `cmd` outside the table. `granted_tier`
    is null when resolution denies.
  - `action` is one bounded label, `cmd` or `cmd:verb`, with each part
    truncated at 64 characters. A non-string `cmd` is recorded as
    `<non-string-cmd>`, never stringified.
  - Request bodies, global values and JIL are never recorded.
- **Policy records**: `policy_loaded` and `policy_reload_failed`. They
  carry no principal and no action, because policy has neither.
  - `policy_loaded` carries `generation`, `digest` and `bindings` (the
    binding count).
  - `policy_reload_failed` carries `generation` (the installed generation,
    which stays active) and `error`. It also carries
    `orphaned_generation` whenever the `policy_loaded` write reported
    failure.
  - That `policy_loaded` line may or may not have landed: an fsync can
    fail after the bytes are out. Seq adjacency decides whether a line is
    void, because the generation is process-local and an older
    incarnation may have used the same number. A failed write attempt
    still consumes its `access_seq`. If a complete `policy_loaded` record
    with the named generation exists at the failure's `access_seq - 1`,
    that record is void. If none exists there, no complete line is void.
  - A later successful reload may reuse the same generation number,
    because a failed reload does not consume it. That later line stands
    (§7).
An `as` wrapper has no receipt of its own (DL-499). Its inner request uses
the same decision records, with the person's `app` realm and unqualified id.

Durability depends on the kind, and each rule is deliberate:

- `access_denied` is synced before the refusal is answered. A storage
  failure still denies. The decision fails closed; the receipt does not
  gate it.
- `policy_loaded` is sync-gated. A policy that cannot be receipted does
  not arm and does not install (§7).
- `policy_reload_failed` is best effort: it is written synced and the
  result is ignored. It reports a failure that keeping the old policy has
  already answered.
- `privileged_admitted` is best effort and unsynced. The admission stands
  when the receipt write fails. The store is the authoritative record of
  what the engine then did. Gating every ops verb on receipt storage would
  turn a full disk into a total operations outage while reads stayed
  open. The corroborating ledger is best effort by ruling.
- `stream_revoked`: the revocation is mandatory and its receipt is best
  effort. The receipt is written synced before the close, and the result
  is ignored. A stream that lost read closes whether or not the record
  lands.

`access_seq` is journal-wide. It continues across engine restarts: the
writer recovers it from the last complete record and makes a best-effort
attempt to heal a torn tail. So complete records carry strictly
increasing seqs across restarts in normal operation. Every write attempt,
whatever its kind, allocates its seq before the I/O. A reported failure
has two cases:

- No complete line landed. The number is a gap once a later write
  succeeds. A restart can reissue it only if no later complete record
  carries a higher seq.
- The line landed complete, and only the I/O after it failed: the fsync,
  the parent-directory fsync that a pending name owes (DL-151,
  DL-314), or the close. The record exists and carries its seq. The void
  rule above exists for exactly this case, and it depends on this
  allocation order.

Recovery reads the last complete record. An unreadable file refuses
arming (§4). A readable file with no complete record starts the series at
zero, so the next append issues 1, as in a fresh journal. One corner is
accepted. If the heal fails and the next append succeeds, that record
joins the torn fragment. Recovery cannot read it, so a later incarnation
can reissue its seq. Where a reader meets a reissued seq, physical file
order breaks the tie.

The policy `generation` is process-local: arming starts every incarnation
at 1. Across restarts, the `policy_digest`, not the generation, identifies
the policy a record was decided under. Decision records carry both. The
digest is `sha256:` plus the SHA-256 hex of the exact map bytes the
loader read.

**Evolution and lifetime** (collected in the `docs/protocol-evolution.md`
§1 matrix):

- The discriminator is the record's `rec` kind.
- Evolution is additive. A writer may add fields, and a reader must
  ignore fields it does not know. An incompatible change takes a NEW kind
  name, as the store does for record kinds.
- Unknown kinds are skipped, not refused. No engine dispatches this
  journal: seq recovery reads only `access_seq`, and every other reader
  reads it as an audit trail. So there is no per-record version field to
  refuse on.
- There is no physical roll. The journal is one append-only file for the
  life of its run root, and it is pruned only with that root. Truncating
  it in place would restart `access_seq` and forge duplicate keys.
- The writer trusts the path it owns. It opens `perimeter.jsonl` without
  the map loader's symlink and FIFO checks. A synced append that CREATES
  the file fsyncs the run root, so the name is durable before the receipt
  it gates is answered (DL-151). An unsynced create does not fsync it,
  because its own bytes are not durable either. It leaves the name
  pending, and the first synced append after it fsyncs the run root
  (DL-314). A directory fsync that fails leaves the name pending
  too, so the next synced append tries again. A writer that opens an
  existing file also starts with the name pending, because an earlier
  process may have created it unsynced. Its first synced append is the
  arming receipt, so the name is durable before the engine serves, and
  arming is refused if that fsync fails. Each recovery, heal and append
  resolves the name again. The run root is owner-only before
  arming (§8), so anything planted at that name is the owner's own act. The one-file
  lifetime holds only while the owner keeps the name bound to the same
  regular file.
- Engine replay and store retention never read or prune this journal.
  The period-model §12 lineage-floor rule resolves to DL-424.
- Choosing when to delete a whole run root is a site retention decision.
  It requires filesystem authority (§2), the adm semantic tier.
  The deployment-runbook §2a retention procedure resolves to DL-424.

## 7. Reload and revocation

Policy is an immutable snapshot with a generation number. Reload is
explicit: write a temp file, fsync it, rename it over the map, and send
`SIGHUP`. The engine arms its `SIGHUP` handler before it binds
`control.sock` (DL-275). So a `SIGHUP` sent once the socket answers is a
reload. A socket file alone proves nothing. A crashed run can leave one
behind, and before the handler is armed the signal keeps its default
action, which stops the process.
`dsl41 run` installs a SIGHUP handler when it begins to serve, after the
estate is prepared and before it takes the run root's lock. Until the reload
handler is installed, a SIGHUP writes one line and changes nothing. The reload
handler is installed before the control socket answers, so from then on a
SIGHUP reloads, as above. From the engine's leave on, SIGHUP is ignored
(DL-581).

`SIGHUP` reloads the armed access map's contents only. It does not reread
the main config or apply estate changes. Main-config host settings,
including the access-map path, apply at restart (DL-437).
`dsl41 reread` reads and stages and `dsl41 update` adopts job configuration through the
[control protocol §2](control-protocol.md#2-transport-and-framing-frozen)
(DL-463).

Install is receipt-gated, in this order: validate the complete candidate,
sync the `policy_loaded` receipt, then install the snapshot. A policy
change that cannot be receipted does not happen, and the old snapshot
stays active. "Complete" means everything the descriptor holds. The
loader reads to EOF, up to a 1 MiB ceiling past which it refuses
(DL-149). So a short read cannot install a valid-TOML prefix. The
temp-fsync-rename procedure keeps the file stable during the read.

Each of these keeps the old snapshot and attempts `policy_reload_failed`
(best effort): a refused candidate, a changed `socket_group` (below), a
failed `policy_loaded` write, a descriptor I/O error during the read, and
a parser error of any kind. The last two are wrapped into the refusal
(DL-149). Reload does not raise. Startup refuses with a configured but
invalid map, or with one whose arming receipt cannot be synced (§4).

`socket_group` is fixed at arming: the name AND the gid it resolved to
(DL-152). A reload is refused whole (`policy_reload_failed`) when it
names a different group, or when its group was renumbered under this
engine. The kernel side of the grant cannot follow a map edit, and a
half-applied change is worse than a restart. When the `policy_loaded`
write reports failure, the failure receipt names the
`orphaned_generation`. That receipt is itself best effort. The line may
have landed complete before its fsync or close failed. Seq adjacency
decides whether a line is void (§6), never a scan for the generation. A
later successful reload may reuse the number, and its line stands (§6).

Connections are **kept** across reload:

- A request is decided under the snapshot current at its admission. The
  next request sees the new policy. An admitted request finishes under its
  original decision; closing connections could not revoke admitted work
  either.
- `subscribe` has no next request. So reload re-evaluates every live
  stream under the new policy and closes exactly those that lost read. It
  attempts a best-effort `stream_revoked` receipt for each (§6).
- OS group changes take effect on reconnect (§3). Forcing reconnects is a
  separate administrative act, not part of reload.

## 8. Filesystem modes

The run root is forced to `0700` (`runner_startup`), so a `0660` socket
alone is unreachable. Traversal of the parent must be granted
deliberately. Arming has two modes, and the map chooses:

- **Armed, owner-only** (`socket_group` absent). The gate, the receipts
  and the actor overwrite are all live. Every mode stays as in the
  zero-config model: `0700` root, `0600` socket, children untouched.
  Nobody but the owner reaches the socket. The perimeter is an audit and
  policy layer for the owner's own connections, and a staging step
  before a group grant.
- **Armed, group-open** (`socket_group` named). The run root becomes
  `0710` with group `socket_group`. The loader resolves the group to its
  gid (§4), and arming applies it here (DL-152). The group gets
  execute-only traversal and no listing. `control.sock` becomes `0660`.
  Its owner stays the run-root owner, and its group becomes
  `socket_group`. At `0700` the root alone fences its children; at
  `0710` it does not: `logs/` and `runs/` are created under the process
  umask, `0755` by default. So arming first **tightens every direct child to owner-only**:
  `0700` for directories and `0600` for files. These are exact modes:
  group and other bits never widen, owner bits can change, and for a
  symlink child the target changes (§4). Later artifacts land inside
  those directories. A test asserts that nothing but the socket is
  group-accessible after arming. The supervisor socket is retired (DL-424).
- Access not configured. Everything stays as in the zero-config model:
  `0700` root, `0600` socket. No gate and no actor overwrite is active,
  and no new perimeter receipt is attempted (§4). A `perimeter.jsonl`
  left by an earlier armed incarnation stays where it is, for the life of
  the root (§6).

Further rules:

- Sockets are created owner-only (`0600`, from the umask at bind). The
  group is set next, and the final mode is applied last. No socket is
  ever group-readable before it carries its group. The socket directory
  is never group-writable.
- The receipt journal (`perimeter.jsonl`, §6) is created owner-only, with
  mode `0600` before the umask, which can only narrow it. The
  child-tightening pass of group-open arming also forces an existing
  journal to `0600`. Owner-only arming leaves the mode of an existing
  file alone. The perimeter never adds group or other permissions to the
  journal. The child pass can restore owner bits (`0400` to `0600`, §4).
- Opening to a group changes exactly three things: the direct children
  tighten to owner-only, the root takes the group and `0710`, and the
  socket takes the group and `0660`. Every further grant, above all log
  visibility for a web tier (§9), is the operator's explicit act, never
  the perimeter's.

## 9. The web tier

`dsl41 serve` is an OS-account service. The engine sees that account as the
peer, and receipts name it. Its backend must be reachable only through the
proxy; bare loopback is not enough on a shared host. Log reading for its
account is an explicit deployment grant.

The proxy authenticates the browser. `serve_people` in `runner_web.py` serves
one UI process per tab under the engine's own account (DL-499).
The site supplies a synchronous `resolve(headers)` returning `(user_id, roles)` or
None (DL-507). `headers` is a read-only copy of the request's headers, taken before
the lookup starts. It reads a name in any case and follows three rules:

- A name that was not sent raises `KeyError`, so `headers.get` can fall back to a
  second name.
- A name sent more than once, or whose value is empty or only whitespace, raises
  `ValueError`.
- Iteration and length cover the names sent, in lower case, each once.

The service names no header. The service calls `resolve` in a thread. An exception,
no answer or an invalid person refuses the tab with HTTP 403 before WebSocket
preparation or process creation.
Two tabs opening together call `resolve` from two threads; it must be safe for that.

`public_url` is `scheme://host[:port]` followed by zero or more `/segment` (DL-507).
The scheme is `http` or `https`. A segment is one or more of `[A-Za-z0-9._~-]` and is
neither `.` nor `..`. Any other scheme, port or path, a trailing slash included, refuses
at startup. The host's spelling is not checked: a host a browser would not send in
`Origin` starts and refuses every tab.

`extra_origins`, empty by default, lists further origins (DL-509). Each is
`scheme://host[:port]` under the same grammar with no path. The UI is reached under
`public_url`'s origin and under each extra origin, at `public_url`'s one base path.
The `host[:port]` parts of all origins, `public_url`'s included, are distinct without
regard to case. A string in place of the list, a non-string item, an item with a path
and a repeated `host[:port]` refuse at startup, before anything is created.

The origin of a request is the origin whose `host[:port]` equals the request's `Host`,
both in lower case and compared whole. A `Host` not sent, sent more than once or equal
to none selects `public_url`'s origin. With no extra origin every request has
`public_url`'s origin. The index page builds its WebSocket and static links from the
request's origin and `public_url`'s base path. Only configured values enter the page;
`Host` itself is never written into it.
Every WebSocket requires an `Origin` exactly equal to the request's origin. Another
origin, or a missing or `null` one, refuses with
`Origin must equal the origin of the request's Host`.

The authenticating proxy protects the whole site. It strips the base path before it
forwards, so the service's routes do not move. It replaces every occurrence of each
header the lookup reads with the authenticated value. It passes `Host` as the browser
sent it, with the port when the origin spells one.
The backend listens on a Unix socket accessible to that proxy.
The library owns the index, static files and downloads.

The hidden `dsl41 ui --web-principal <JSON>` option takes exactly `user` and
`roles`. `user` is a non-blank string of Unicode scalar values.
`roles` is a list of such strings; it may be empty.
There are no further size bounds in dsl41. A bad value exits 2 before connecting.
The UI's actor text is `app/<user>`.
Every request and subscription from its `ControlClient` carries the wrapper:

```json
{"v":5,"cmd":"as","user":"alice","roles":["operators"],"request":{"cmd":"status"}}
```

Only an armed estate accepts `as`, and only when the connection's kernel uid
is the engine's effective uid. An unarmed estate answers `access_denied`:
`as needs an access file (access-model ss9)`.
Another uid answers `access_denied`:
`only the engine's own account may use as (access-model ss9)`.
These checks precede wrapper validation.

The outer keys are exactly `v`, `cmd`, `user`, `roles` and `request`.
The person follows the rule above and `request` is an object.
The inner `v` is absent or the same integer as the outer `v`.
A malformed wrapper answers `invalid_argument`, with text naming the bad field.
These refusals have `refused: true`, no read header and no receipt.
The connection stays open. The outer version door runs first (§5).

The gate unwraps once. It decides, stamps, fingerprints and dispatches only the
inner request as `Principal("app", user, frozenset(roles))`.
A nested `as` is an ordinary unlisted command and the gate denies it (§10).
The connection keeps its OS principal. A wrapped subscription registers the person
for policy-reload revocation (§7). Roles do not enter mutation fingerprints.
An exact retry by the same person still matches when its roles differ, if admitted.
Another person's reuse of the retained request id answers `request_id_reused` (§3).

A detached UI exits 2 when status answers `ok: false` with `access_denied`.
It prints the engine's text on stderr and asks for no trace.
A detached viewer finishes its first refresh before starting its subscription.
Other faults keep the visible-query-fault behavior (DL-187 item 6).
`run --ui`, which owns the engine, keeps that behavior for every status fault.
`dsl41 serve` uses the OS account of its UI children; it states no person.
Synchronous CLI clients state no person either.

The [deployment recipe](deploy.md#serve-people-behind-the-authenticating-proxy)
gives the unit, proxy, access file, start script and limits L1 to L10.

## 10. The verb table

The table is closed, and the default is deny. A dispatcher `cmd` without
a row here is a test failure: the completeness gate diffs the dispatcher
against this table. A `cmd` outside the table is denied at runtime.
Classification is by `cmd` alone (§5). The perimeter admits any verb
string inside a listed `cmd`, and the DISPATCHER then refuses an unknown
one. These are two refusals from two owners. A dispatcher refusal after a
perimeter admission still leaves its `privileged_admitted` receipt (§6).
So the verb column below is the dispatcher's accepted set, listed here
for the tier it falls under. It is not a second classification axis.

| cmd | verb | tier |
| --- | --- | --- |
| `status`, `trace`, `transitions` (DL-536), `history` (DL-540), `explain`, `spec`, `deps`, `timers`, `plan`, `global`, `globals`, `subscribe` | — | read |
| `sendevent` | the externally injectable verbs (control-protocol §3): `STARTJOB`, `FORCE_STARTJOB`, `CLEAR_SCHEDULE_FAULT`, `KILLJOB`, `SEND_SIGNAL` (DL-586), `ON_ICE`/`OFF_ICE`, `ON_HOLD`/`OFF_HOLD`, `ON_NOEXEC`/`OFF_NOEXEC`, `DISARM` (DL-158), `RELEASE_RESOURCE` (DL-256), `SET_GLOBAL`, `CHANGE_STATUS`. The internal EventKinds (`STATUS`, `TIMER`, the alarms) have no wire door: the dispatcher refuses them like any unknown verb | ops |
| `engine_stop` (`dsl41 engine stop`: drains the engine and ends its process) | — | adm |
| `catalog` (the running catalog, settings, rev, statuses and host settings; DL-437) | — | read |
| `reread`, `update` (engine-owned preview and direct application; DL-463, DL-567) | — | ops |

CLI semantic tiers (the only enforcement is filesystem access, and these
tiers enforce nothing, §2):

- Read-shaped: `query *`, `journal`, `runs`, offline `rehearse`, and
  compiler commands (`lint`, `viz`, `equiv`, `decompile`, `build`, `nav`,
  `folds`, `minify`, `resolve`). These can read local inputs or write output files;
  their socket tier grants no filesystem rights (§2).
- Ops: `sendevent`, `off-hold-all` (a sweep of `sendevent
  OFF_HOLD` requests, so ops by composition; DL-311, DL-423), `reread` (the OPS
  preparation request; DL-463, DL-567) and `update` (the socket's `update`, DL-432, DL-567).
- Adm: `run`, `engine stop` (the socket's `engine_stop`, the systemd unit's
  `ExecStop`), and `serve` (it exposes the web service).

DL-421, DL-422 and DL-423's release/estate tier rules resolve to DL-424.
The host, supervise, seal, audit and verify surfaces also resolve to DL-424.

`ui` has no single tier. Its panes are reads and its console sends ops
verbs, so each request meets the table above on its own.

In the TUI, a read session may show the mutating console disabled as a
courtesy. The server's refusal is the authority either way.

## 11. Non-goals and deferred seams

- No fourth tier and no per-verb exceptions (§1).
- No LDAP, OIDC or PAM client in core, ever. Integration is the proxy's
  job.
- No plugin API. The role map and the one-request `as` wrapper are protocol
  seams. The site imports `serve_people` with its own lookup (§9, DL-499).
- The supervisor socket and its deferred gate are retired (DL-424).
- The CLI `seal` staging/commit seam resolves to DL-424.

## 12. Test obligations

Tests are named `test_access_*`. These obligations hold (DL-146):

1. Zero-config estates: no behavior change anywhere. The whole existing
   suite is the fixture.
2. Configured but invalid map: startup refuses. Reload keeps the old
   policy and attempts the failure receipt (best effort, §6).
3. Resolution order: a user row beats group rows, the highest group wins,
   `unmapped` applies last, and realms never cross-match.
4. Gate coverage: every dispatcher `cmd` has a row (the completeness
   gate), `subscribe` is gated, and a denial consumes no engine index.
5. Denied mutation: `refused: true`, the receipt synced before the
   answer, and the store untouched. A receipt write that fails still denies
   (§6).
6. `privileged_admitted` is attempted for every ops admission. A failed
   write does not block the admission (§6).
7. Reload: connections survive, and the next request sees the new policy.
   A live subscribe stream that lost read closes, and its
   `stream_revoked` receipt is attempted (revocation mandatory, receipt
   best effort, §6).
8. Modes: armed group-open gives `0710`/`0660`, with an owner-only store
   asserted. Armed owner-only (no `socket_group`) leaves `0700`/`0600`
   unchanged with the gate live. Unconfigured leaves `0700`/`0600`
   unchanged.
9. Peer credential absent with access configured: the connection is
   refused.
10. With access configured, the authenticated spelling replaces the claim
    in every stored mutation and its fingerprint. A
    role-map edit changes no fingerprint: an ADMITTED retry survives reload, while
    admission itself is decided under the current policy (§3: a lost tier
    means a denied retry). Without access, actor bytes pass through
    unchanged.
11. `runner_access.py` is under CI's 100% branch-coverage gate
    (`[tool.coverage.report]`). A test exercises every refusal arm; no
    arm is only claimed.
12. The DL-421 release-service action-list obligation resolves to DL-424.
13. `as`: the READ/OPS/ADM matrix covers user and role bindings, catalog projection,
    actor stamping, retries, malformed wrappers and one-request scope (DL-499).
    An unarmed estate or another uid refuses without a receipt.
    Wrapped streams lose READ on policy reload and close under the person's name.
14. Person-aware UI paths use `ControlClient` for every request and subscription.
    A denied detached status read exits 2 before the history read; other faults and `run --ui`
    retain DL-187 item 6. Bad principal JSON exits before connection.
15. The real pinned web application runs on a Unix socket. Refused upgrades start
    no process. Concurrent tabs keep separate persons and shell metacharacters
    arrive literally. One tab reaches an armed engine; an unmapped person is denied.
