# Wrapper protocol — the wrapper's public contract

Status: frozen. DL-42 item 3 freezes the spool format and the wrapper
input spec. Each change to a frozen item needs a decision-log entry.
For the architect: this page fixes wrapper input, process evidence and
recording behavior. The [architect track](../README.md#documents) links
the engine design. [Runner design §7](runner-design.md#7-journal-and-recovery-e1-prod-grade)
owns interruption plans and restart; the wrapper does not choose them.
The implementation is `runner_wrapper.py` and `runner_procid.py`.

## 2. Wrapper input spec (frozen)

The wrapper's stdin is its one channel with the spawner (DL-575). Its
first line is the input: one JSON object and a newline. The input ends at
its newline; the wrapper does not wait for the pipe's EOF, and an EOF
before any newline ends the input too. JSON escapes every newline inside
a string, so the object is one line. The newline is the line's last byte.
Until the whole line has reached the kernel, the wrapper cannot have read
the newline and has launched nothing, so a spawner stop in that time kills
it (DL-359). Once the line has reached the kernel, the wrapper may have
read it or may read it later, so the spawner does not kill it. Then a
KILLJOB writes its `kill` line (§2a) and leaves the pipe open; every other
stop, and a cancel at the spawner's teardown, closes the pipe. The spawner
signals no command itself and waits for the wrapper's exit (DL-576).
The wrapper reads the line without a buffer, so the bytes after the
newline begin the next line. It then keeps the pipe on a
close-on-exec descriptor as the lifeline and points descriptor 0 at
/dev/null. The spawner runs the wrapper **by file path**
(`sys.executable <path>/runner_wrapper.py`), never with `-m`, so the
wrapper's runtime imports stay in the standard library.

```json
{
  "version": 2,
  "run_id": "uuid4 string identifying this attempt, from its dispatch (DL-428, DL-429)",
  "job": "job name",
  "run_number": 3,
  "command": "shell script (profiles already composed)",
  "run_dir": "/abs/path/runs/<job>.<run_number>/<ordinal>",
  "stdout_path": "/abs/path (opened APPEND)",
  "stderr_path": "/abs/path (opened APPEND)",
  "stdin_path": null,
  "grace_seconds": 10.0
}
```

`run_id` must match a **filename-safe grammar** at the wire:
`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`.
This is the canonical uuid4 string form (DL-118, DL-129).
Any other value is refused before anything is created.

`run_dir` is `<run_root>/runs/<job>.<run_number>/<ordinal>/` (DL-428,
DL-429). The ordinal starts at 1 for each run. One attempt has one
`run_id` and one directory; replacement attempts of the same run have
different ids and directories. The spawner owns the path. Path identity
uses resolved paths, so relative, absolute and symlinked paths to the
same directory agree.

- The lifeline: the wrapper's stdin after the input line. Its **write end
  lives in exactly one process, the spawner** (fd-hygiene invariant,
  leak-tested). Its EOF means that the parent died, `kill -9` included, or
  that the spawner closed it.
- `stdin_path: null` means /dev/null. The wrapper opens stdout and stderr
  for append, mode 0600 when it creates them (DL-66). Before the wrapper
  starts, the adapter truncates each explicit output whose mode is truncate
  (`>`, or no prefix under `engine.std_file_mode = "truncate"`) when it
  opens as a regular file. A failed open and a target that is not a regular
  file are left to the wrapper's own open (DL-460, DL-492).
- `grace_seconds`: the SIGTERM→SIGKILL window of the stop sequence the
  pipe's EOF starts: every spawner stop but a KILLJOB, and the parent's
  loss. A KILLJOB's `kill` line carries its own list, the signals five
  seconds apart (DL-462, DL-576).
- `shell`, optional: an absolute path without NUL, default `/bin/sh`. The child
  runs `[shell, "-c", command]` (DL-492).
- `limits`, optional: a list of `[resource, soft, hard]` triples. `resource`
  is the host's integer `RLIMIT_*` number. Soft and hard values are integers
  or null for unlimited; booleans are refused. An absent list applies no
  limits. The child restores signals, then sets these limits before exec
  (DL-492). Profiles can lower them.
- `env`, optional: an object of strings the command gets on top of the
  wrapper's environment, the invocation the attempt's `dispatch` record
  holds. Any other value is the spec refusal.

The adapter supplies absolute stream paths resolved before dispatch
commit; the wrapper consumes them literally (DL-447). It performs no
environment substitution in these paths. Relative job paths anchor at
dispatch cwd. The adapter starts the wrapper with the engine's captured
startup environment, less three groups of names:

- `AUTOSERV`, `AUTOSYS`, `AUTOUSER` and `AUTOROOT`;
- the generated invocation names `DSL41_JOB`, `DSL41_RUN_NUMBER`,
  `DSL41_SCHEDULED_AT`, `DSL41_ATTEMPT`, `DSL41_RUN`, `DSL41_COOKIE`,
  `AUTO_JOB_NAME` and `AUTORUN`, which never come from inheritance (DL-447);
- `DSL41_SOCKET` (DL-459).

Only the explicit `env` overlay can supply the four instance names. That
overlay also supplies `AUTO_JOB_NAME`, `AUTORUN=S-N` and the `DSL41_*`
invocation values. It supplies `DSL41_SOCKET` only when the engine has a
socket (DL-459). The input version is 2. Version 1, the object read to EOF
beside a `lifeline_fd` that named a second pipe, is retired: the wrapper
refuses it by name with its entry (DL-575).

The spawner sends every key in the JSON example (DL-150). The wrapper
itself requires the keys §4 step 6 names and defaults `stdin_path` and
`grace_seconds` there (DL-444). `env` is optional (DL-428); `shell` and
`limits` are optional (DL-492). `version` and `run_number` are integers,
never booleans. `run_id`, `job`, `command`, `run_dir`, `stdout_path` and
`stderr_path` are strings. `stdin_path` is a string or null.
`grace_seconds` is a **finite** number, representable as a double, zero
or more (DL-151).
`job` names one directory component: it must not be empty, must not hold
a path separator, and must not be `.` or `..`.

**No string value may hold a NUL**: not `job`, not `command`, not any path
(DL-151). An embedded NUL makes `os.path`, `os.open` and the spawn raise
`ValueError`, not `OSError`. The wrapper's spec check refuses it by name, as
a spec refusal (§4 step 6), before anything durable is written.

An **unknown key is refused** (the spec refusal). The object is frozen, so a key
that this list does not name has no pinned type. This is the one
place in the protocol where an unknown field refuses instead of being
ignored.

### 2a. The inputs after the spec line

After the input line the spawner can give the wrapper three inputs. Each
line is one JSON object with exactly one key (DL-575):

| Input | The wrapper |
| --- | --- |
| `{"signal": [n, ...]}`, positive signal numbers | While no stop sequence runs, it sends each number to the command's process (the leader's pid, not its group), in order, at once. The command runs on, and nothing is recorded. With no command running (none started, or its exit seen), or after a stop began, also in the same read as the `kill` line, the line is ignored with one line on stderr. A signal the host refuses (EPERM) is skipped with one line on stderr. |
| `{"kill": [n, ..., 9]}`, positive signal numbers ending with KILL | It starts the stop sequence with this list on the command's group, the signals five seconds apart (DL-462). |
| the pipe's EOF | It starts the stop sequence TERM, then KILL after `grace_seconds`, on the command's group. |

A number must be a signal of the wrapper's host. A line may arrive in
pieces; the wrapper joins them. Any other line, one nested too deep for
the decoder included, is ignored with one line on stderr. An attempt has one stop sequence: the first `kill` line or the
EOF starts it, and a later `kill` line or an EOF during it changes nothing.
So a wrapper in a `kill` line's sequence when the engine dies still records `kill requested`.
The wrapper sends no reply. Its files and its exit are the answer.
The engine writes a `kill` line for a KILLJOB of any origin, as one write
smaller than PIPE_BUF; it writes no `signal` line yet (DL-576).

## 3. Spool format (frozen)

`spawn.json` and `status.json` live in `run_dir`. Every write uses the
durability liturgy: a temp file in the same directory, fsync(file),
rename, fsync(directory). `run_dir` must be on a **local** filesystem,
because a rename over NFS has ambiguous crash semantics. Each file holds a
single JSON object. The wrapper writes its two files, `spawn.json` and
`status.json`, with sorted keys and one trailing newline. Consumers must
ignore unknown fields (forward compatibility). `version` increases only
on an incompatible change.

A consumer of `spawn.json` or `status.json` must **refuse** a `version`
that it does not implement. `true` and `1.0` are not the integer 1
(DL-151). The rule is tolerant on fields and strict on versions: the
`Wrapper-owned spool files` row of `docs/protocol-evolution.md`. The engine
treats an unsupported version as unread, so it cannot supply an outcome
(DL-151, DL-229). At restart an unread record is
quarantined under DL-433; it does not become a guessed completion.

An **absent** `version` passes the spool reader. These two files form the
wrapper-owned spool row of the evolution matrix, and that row alone passes
an absent version (`docs/protocol-evolution.md` §1, DL-227, DL-229).

### spawn.json — written by the wrapper immediately after spawning

```json
{
  "version": 1,
  "run_id": "…", "job": "…", "run_number": 3,
  "wrapper_pid": 4242,
  "wrapper_start_time": "lstart:Sat Jul 11 14:19:32 2026",
  "command_pid": 4243,
  "command_pgid": 4243,
  "command_start_time": "lstart:Sat Jul 11 14:19:32 2026",
  "boot_id": "D985983E-…",
  "started_at": "2026-07-11T12:23:55.123456+00:00"
}
```

- Start-time tokens are opaque strings. On Linux the token is `ticks:<n>`
  (field 22 of /proc/pid/stat), compared for exact equality. On macOS it
  is `lstart:<ps -o lstart= output>`, compared within ±2 s, because ps
  rounds to whole seconds. **If the live token of a pid does not match the
  recorded token, never signal that pid** (PID-reuse guard, DL-41a item 5).
  A zombie (exited, not yet reaped) is not alive for this guard, although
  its token still matches: it is already dead (DL-322).
- `command_pgid == command_pid`: the command leads its own process group.
  The wrapper is NOT a member of this group, so that a group kill can never
  kill the recorder before the recorder writes its record (DL-41a item 2).
- `boot_id` (kern.bootsessionuuid / /proc/sys/kernel/random/boot_id): a
  mismatch with the current boot voids all liveness checks and proves that
  nothing survived (DL-42 item 5).
- Timestamps are aware-UTC ISO-8601.

### status.json — written by the wrapper before reaping

```json
{"version": 1, "run_id": "…", "job": "…", "run_number": 3,
 "outcome": "exited", "exit_code": 7,
 "ended_at": "2026-07-11T12:23:56.357872+00:00"}
```

The wrapper writes this record before it reaps, on every path where
`spawn.json` landed. One path is the exception: `spawn.json` could not be
built or written durably. No process identity is then relied on. The wrapper
ends what it started (the command's group, or the leader alone when the group
cannot be signalled), reaps it, then attempts the `status.json` write as a
best effort and exits 3. E7 covers
the file's absence on that path (DL-229, DL-502).

Each attempt has at most one `status.json`, and it holds exactly one outcome:

| outcome       | extra fields        | meaning                                    |
|---------------|---------------------|--------------------------------------------|
| `exited`      | `exit_code`         | the command exited on its own while the lifeline was open |
| `signaled`    | `signal`            | the command was killed by a signal that no stop sequence of the wrapper sent, while the lifeline was open; a signal a `signal` line named counts (DL-575) |
| `terminated`  | `cause`, `observed` | the attempt ended with a stop: the lifeline lost (`cause: "parent lost"`), a `kill` line (`cause: "kill requested"`, DL-575), or a spawn record that could not be built or written. `observed` carries the command's end: its own exit or signal if the wrapper saw it at either look around the lifeline read that found the stop (§4 steps 3 and 5, DL-503, DL-544), or the end the wrapper's stop sequence caused. It is null when the stop came before the command started (§4 step 5) |
| `spawn_failed`| `error`             | the wrapper could not open the command's stdin, stdout or stderr, could not execute the selected shell, or could not set a child limit (DL-150, DL-492) |

`ended_at` is the time the wrapper observed the leader's exit; with no
command started it is the time of the record, and the engine keeps the
record with `launched` false (DL-575).

No outcome of a command that ran is written as an absent file. The
**absence** of `status.json` means one of four things: the recorder itself
was killed (-9); the machine died; the wrapper refused the spec before it
spawned anything (§4 step 6, exit 1 or 2); or a record could not be built or
written (exit 3) (DL-150). These are evidence gaps; the attempt's first stop
and the interruption rule decide their consumer meaning (DL-424).
The wrapper also reports a spec refusal or a record failure on stderr.

The wrapper's exit code only tells the engine to read evidence. It never
decides an oracle status. The engine first translates the spool into an
attempt outcome (DL-426), then chooses its follow-up plan
([runner design §7](runner-design.md#7-journal-and-recovery-e1-prod-grade),
DL-424, DL-429):

| Evidence | Attempt outcome | Consumer action |
| --- | --- | --- |
| `exited`, before a stop | `natural{exit_code}` | Feed the raw code through SEM-09; a failing code of a CMD job whose run is still STARTING or RUNNING and that has an `n_retrys` try left dispatches the next attempt instead, and nothing is fed (DL-485). |
| `signaled`, before a stop | `natural{signal}` | Feed TERMINATED (E8). |
| Any record of a command during the attempt's stop | `stopped{cause}`, the first cause the engine recorded, whatever the record's (DL-576) | Apply the interruption rule. |
| `terminated`, `parent lost`, with no stop recorded (a restart's) | `stopped{lifeline}` | Apply the interruption rule. |
| `terminated`, `kill requested`, with no stop recorded (a restart's) | `stopped{oracle_kill}`: only an oracle kill writes a `kill` line | Apply the interruption rule: plan `none`, the oracle ended the run. |
| `spawn_failed`, or a spawn record that could not be built or written | `spawn_failed` | Feed FAILURE `wrapper_spawn_failed`; retain whether launch occurred. |
| No readable record (wrapper gone, unread version, or restart) | `unobservable` | Apply the interruption rule. |

The interruption rule can replace an idempotent attempt without ending its
run, hold a marked job or a run at its attempt limit, or preserve an oracle
end. Missing records are not unconditional FAILURE `exit_status_unobservable`:
DL-424 limits E7 to unobserved exits outside the interruption rule.
At restart, a missing record carries the first stop's cause or
`engine_death`. A restart reads each open attempt once and waits for no
previous wrapper (DL-433). It ends what its first reading found before the
engine serves (DL-576). Mismatched or unreadable records cause quarantine with
evidence; a missing record or failed process scan does not (DL-433). A
valid spawn retained during quarantine names only a candidate group.
DL-431 identity proof governs Linux cookie cleanup; off Linux or without a
cookie, the leader-token guard governs the group ladder (DL-444). The
signalling primitive is DL-436's, with no per-target fallback after a pidfd
failure.

### DSL41_RUN env tag — forensics only

The tag is base64url JSON `{"boot_id", "job", "run_id", "run_number"}` in
the command's environment. The engine computes it before dispatch and
records it in the dispatch's `env` overlay; the wrapper sets the same value
for the command (DL-447). Never use it for identity decisions. macOS
KERN_PROCARGS2 omits the environment for restricted binaries (/bin/sh),
and Linux /proc/pid/environ is ptrace-gated (DL-41a item 5, probed
empirically).

### DSL41_COOKIE env variable — the process cookie (an addition)

DL-431 and DL-433 define the process cookie. It adds no spec key, spool
file or wrapper behaviour: it uses the optional `env` field (DL-436). The
engine reads it at a restart and for a wrapper lost while the engine runs,
and never for a running attempt (DL-576).
The engine puts `DSL41_COOKIE=<root_id>.<run_id>` in the spec's
`env` for every command attempt, and in the wrapper's own environment.
`root_id` names the run root: a uuid written to the store's `meta` at
genesis and read at every restart (DL-433), so one
prefix covers every attempt of the root, whichever engine start launched
it. `run_id` is the attempt's. The command gets the variable through
`env`, and its children inherit it.
On Linux, with or without pidfd support, the engine reads
`/proc/<pid>/environ` of the processes its uid may read. A process that
carries an attempt's cookie belongs to that attempt, whatever its
process group (`runner_procid.ours`). The wrapper is left out by the pid
`spawn.json` names. EACCES/EPERM skips an unreadable process and counts
it; ENOENT/ESRCH means gone. Other read failures hold cleanup as unknown
(DL-431).
What is left of an attempt is the live membership of its proven process
group and the processes that carry its cookie. A leader's start token or
a member's cookie proves the group. Proof lasts until a reading finds it
empty; a later nonempty group with no proof is left alone (DL-431). Both
are taken as reliable: the engine is an orchestrator, not a jail.
Nothing is looked for after an attempt ended (DL-576). A wrapper that
exits with no status and that the engine did not kill is lost: the
processes carrying its attempt's cookie are read twice, 50 ms apart, and
each one is KILLed with a plain `os.kill`.
The limit: outside the recorded group the engine sees only what the
scan can read. A process that leaves the group and drops the cookie
(`setsid` with an exec that removes the variable, or with a main thread
that exits), one that leaves it and turns non-dumpable (`ssh-agent`
does both), and one that leaves it under another uid (a setuid helper)
are beyond the engine by design.
Calling `setenv`, `unsetenv` or `clearenv` after the exec does not
change what `/proc/<pid>/environ` shows. The systemd unit's cgroup is the
stronger fence. Signals use a pidfd where supported (DL-436). A pidfd open
or send failure never falls back to `os.kill`. Without pidfd support,
the engine re-reads the start token (`proc_start_token`, `/proc/<pid>/stat`
field 22) and calls `os.kill` only if it still matches the scanned token.
The race between that check and the signal is accepted: the engine is an
orchestrator, not a jail. Both primitives use the same ownership scan. A
restart's ladder uses TERM, grace and KILL (DL-462). One log line per serving start
with a run root names the primitive; in-memory rehearsals print none.
On other platforms, and for an attempt dispatched without the cookie, the
(pid, start-time) tuple and the process group decide (DL-436).

## 4. Wrapper behavior (frozen semantics)

1. The wrapper runs in its own session (`setsid`). The command runs in its
   own process group (`setpgid(0,0)` equivalent at spawn). The child
   restores the default signal dispositions before exec. SIG_IGN is
   inherited across exec, so without the reset the command would ignore a
   graceful SIGTERM. It then applies the input limits and executes
   `[shell, "-c", command]` (DL-492).
2. The wrapper ignores SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGUSR1 and
   SIGUSR2. SIGKILL, SIGABRT, any other signal whose default action
   terminates and that the wrapper does not ignore, or machine death
   silences it. The engine applies the attempt rule above (DL-229, DL-424).
3. The event loop is a SIGCHLD self-pipe plus select over {self-pipe,
   lifeline}. The self-pipe is also the interpreter's wakeup fd, so the
   signal writes to it at delivery. A command that exits just before the
   select starts still wakes the wrapper. On every wakeup, whichever
   descriptor woke the select, the wrapper checks for child exit and THEN
   reads the lifeline, both without blocking (DL-544). It acts on the lines
   it read in their order (§2a): a `signal` line's signals go to the
   command's process. An exit seen with the lifeline still open and no
   `kill` line at that read is recorded as it is seen: the engine outlived
   it. With the lifeline lost at that read, the record is
   `terminated / parent lost` and an exit already seen goes inside
   `observed`, whatever its kind (DL-503). A `kill` line read before the
   EOF makes the cause `kill requested` (DL-575). So an exit that follows the
   engine's death, such as one the unit's TERM caused, belongs to the
   engine's loss. Two limits remain. A command that finished by itself is
   recorded the same way when the engine's death follows its exit before the
   lifeline read (DL-544). The engine reads that attempt as
   `stopped{lifeline}`, and the interruption rule (§3, DL-424) runs it again
   or holds its job.
   An engine child still between fork and exec holds the lifeline's write
   end for a moment, and a read in that moment finds the lifeline open
   (DL-503). A living engine also closes the
   lifeline: for every stop but a KILLJOB, which writes its `kill` line, and
   when an attempt's task is cancelled at teardown (DL-576). An exit seen
   after that close is recorded `terminated / parent lost` as well (DL-503).
4. On exit, the wrapper observes the exit with waitid(WNOWAIT), writes
   status.json, and then reaps. A stopped, continued or trapped report is
   not an exit: the command is still running (DL-300).
5. On a `kill` line or the lifeline's EOF, the wrapper takes an exit that is
   already there. When the check before the lifeline read saw none, it checks
   once more, so the group of a leader that exited between the two reads gets
   no signal (DL-544). Else it runs the stop sequence (§2a): the line's
   signals five seconds apart, or SIGTERM and SIGKILL after the grace period,
   each to the command's process group. The leader stays unreaped for the
   whole sequence, so its pid and its group id cannot pass to another
   process. While the leader lives, a wait ends at its exit or at the next
   signal's time. After the leader's exit the sequence goes on while the
   group has a live member and ends as soon as it has none; the wrapper looks
   at the group every 100 ms, a zombie is no live member, and a look that
   cannot be made counts as one that may live. After the last signal it waits
   for the leader's exit alone (DL-575). Then the wrapper writes `terminated`
   with the cause of the stop and the command's end in `observed`, reaps and
   exits. A command's own exit with the lifeline open is recorded as step 3
   says, and nothing is looked for after it. The status is written after the
   group's sequence, so a restart within the grace can find no status; it
   then ends the attempt `unobservable{engine_death}`, and the interruption
   rule applies as for `stopped{lifeline}`. Where `os.waitid` is missing
   (macOS before Python 3.13) the look reaps the leader, which frees its pid
   and group id: there the sequence ends at the leader's exit and signals
   nothing after it.
   After the wrapper opens the job's files and before it starts the command,
   it reads the lifeline once. With a `kill` line or the EOF already there it
   starts no command, writes `terminated` with that stop's cause and a null
   `observed`, and exits. `spawn.json` is then never written (DL-575).
   Where the group cannot be signalled the leader alone gets the signal (macOS
   answers EPERM for a group that holds only the unreaped leader, and the
   proof of that runs `ps`, DL-502).
6. The wrapper exit code is a notification only: 0 = a status record
   exists, 1 = an unreadable spec, a missing key or any other uncaught
   error, 2 = the spec refusal, 3 = a record could not be built or written (for example
   ENOSPC). The spec refusal comes before anything spawns. It refuses a `version` that is absent or is not
   the integer 2 (`true` and `2.0` are refused); version 1 is refused by name
   as retired (DL-575). It refuses a `lifeline_fd` as an unknown field, and a
   present `grace_seconds` that is not a finite number of zero or more. It also refuses mistyped `shell` or
   `limits` (§2, DL-492). A boolean is not a number (DL-229).
   Readable JSON that is not an object is a spec refusal and exits 2 before
   any durable effect (DL-444). Malformed JSON exits 1 before any record.
   So does a spec that lacks a key the wrapper reads with no default: `run_id`,
   `job`, `run_number`, `command`, `run_dir`,
   `stdout_path`, `stderr_path` (DL-150). The wrapper defaults are
   `stdin_path` (null, meaning /dev/null), `grace_seconds` (10.0), `shell`
   (`/bin/sh`) and `limits` (empty, DL-492). status.json is the sole data
   channel, and its absence reads the same way whatever the exit code was.

Citation pointers:

- DL-226 — the engine outcome and interruption mapping is defined in §3 (DL-424, DL-426).
- period-model §11a (`period-model.md`, retired) — DL-424 defines the exclusion; DL-428 fixes the attempt spool and invocation.
