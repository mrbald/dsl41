# Operate an estate

For the operator writing a site's procedure for changing an estate and releasing
held jobs. Use [deployment](deploy.md) for installation, startup and recovery.
The [operator track](../README.md#documents) also covers incidents.

## Decide how changes reach the engine

Editing files leaves the running configuration in place. Record where the
estate files live. Decide who may deliver, review and
apply a change, what checks it must pass and who needs
notice before and after an update. Record those decisions before go-live.

For the commands below, set `DSL41_SOCKET` to the engine's control socket or
pass `-S PATH`. Both `reread` and `update` need the
[ops tier](access-model.md#1-the-model) and an estate launched with a main
config (DL-463, DL-567).

### Review and apply a change

1. Run `dsl41 lint --config PATH` and `dsl41 rehearse --config PATH` with
   the main config. Both print every lint finding left after the ignore list.
   Decide which findings block the change with `[lint] refuse`
   ([start the estate](deploy.md#start-the-estate), DL-483).
2. Run `dsl41 reread` to preview the files the launch config selects. Check
   the changes, findings, stops and whether the engine staged a read. A new
   preview replaces the previous read or clears it. A preparation failure,
   such as a change to host settings, prevents staging. It does not by
   itself change the exit code.
3. If the site approves the staged read, use `dsl41 update NAME --wait`.
   Replace `NAME` with the 12 hex digits the preview printed. The engine
   checks the current job state and applies the files it read at preview
   time. Later file edits wait for another read. A restart or a successful
   application clears the staged read. If the name is stale, preview again
   and review the new result before applying it (DL-569).

When the site allows a single step without a separate preview,
`dsl41 update --reread` clears the staged read when it starts
preparing the files from disk. It reads and applies those files together.
Bare `dsl41 update` exits 2. See
[reload a changed estate](deploy.md#reload-a-changed-estate) for pending
updates and uncertain outcomes.

### Choose the update window

A preview exits 1 when it lists running jobs to stop or forecasts a
`tree_active` refusal. It exits 2 when it cannot get a diff, including when
it cannot reach the engine. Exit 0 means it lists no stops and forecasts no such refusal.

**A preview can miss a process the update will stop.** The preview lists
changed or removed non-box jobs in STARTING or RUNNING. An update also
stops a process the engine still owns for one of those changed or removed
jobs, even if someone set its status to INACTIVE. An earlier run can still be stopping
after a status change or KILLJOB. Allow for those stops in the window.
The update reply reports the stop count and up to three names (DL-525).

The update applies all changes together once every required stop has
finished (DL-522). While it waits, the engine defers launches for the
added, changed and removed jobs (DL-527). An update never restarts a box.
An update that changes box membership is refused as a whole with
`tree_active` if it would stop any job or if a job in an affected tree
is queued, starting, running or still has a process. Wait for those jobs
to clear (DL-559).

### Decide what to seed and what to keep

- **New jobs.** Decide whether to make a job eligible immediately or load it
  with `status: ON_HOLD` for a named person to release. A job's `status:`
  line seeds hold, ice or noexec, or a SUCCESS, FAILURE or TERMINATED status
  without a run. It takes effect on first start of a fresh root and when
  an update adds the job, including a job added back after removal. A restored
  name also keeps its previous flags and run counter. A hold can return
  even without a new hold in the files.
  An update never seeds a retained job again. A hold the operator released
  stays released (SEM-24, DL-531, DL-561).
- **New globals.** A fresh root takes the values in `insert_global`.
  An update seeds a newly declared global only if it has no value. A
  manual value survives. A declaration present in both estates seeds
  nothing, even if its value changed or someone deleted the live value.
  A restart does not seed globals again, but it finishes any seeding
  owed by an applied update. Use `dsl41 sendevent SET_GLOBAL -G NAME=value`
  for a live change (SEM-08, DL-579).
- **State outside the files.** Holds, ice, noexec flags, globals and manual
  statuses live in the run root. An update keeps completed statuses and holds
  of retained jobs whose runs it does not restart. Decide how to record
  this state and when to [take a backup](deploy.md#take-a-backup-for-restore).
  Check [what a fresh root loses](deploy.md#upgrade-the-engine).

Changing only a retained job's `status:` line records the new seed.
The edit does not change a live flag or status, or stop a running job
(DL-533). The preview and applied update count these edits under
`status line only`. If a box also changes membership, the preview counts
it once under changed for membership and the applied update counts the
seed edit under `status line only`. Each summary counts that box once.
A member with a seed-only edit still counts in the tree check.
A queued, starting or running member or one with a process still owned
by the engine blocks the entire update (DL-559).

For a change to or from SUCCESS, FAILURE or TERMINATED, the row explains
that the seed leaves the live job as it is. To change a live flag, use
its own `sendevent` event. For a status, use `dsl41 sendevent CHANGE_STATUS`.
Check current state first. Either action can start the job or its dependants
([send the intervention](incident-triage.md#send-the-intervention), DL-561).

### Go back to earlier files

Restore the earlier files, run `dsl41 reread` and review the result. If a
read was staged and approved, apply its name as above. There is no command
to select an earlier applied configuration. Going back is another update
with the same stop rules. It cannot reverse a stop or undo effects outside
the engine (DL-424).

## Release a go-live that loads every job on hold

A site can load every job with `status: ON_HOLD` and release holds by hand.
First complete the
[recovery procedure](authoring.md#62-write-every-job-to-survive-interruption)
for any interruption hold. A release can start work immediately.

- An idle top-level command job or box with no schedule, start condition or
  pending start stays idle. Its status and run number stay the same. Send
  STARTJOB when a new run is safe. Starting a manual box lets eligible
  members start (SEM-10, SEM-21, DL-599).
- A top-level file watcher can start watching even without a schedule.
  A job whose condition holds, a scheduled job armed by a tick during
  the hold or a member of a running box can start if its other gates
  admit it. A queued job returns to the queue scan (SEM-21, DL-50, DL-54).

Inspect `dsl41 query status --brief` and run `dsl41 off-hold-all --dry-run`
to list held jobs. If the order matters or a job must stay held, release
jobs individually with `dsl41 sendevent OFF_HOLD --job NAME`.

`dsl41 off-hold-all` reads status again. It sends one `OFF_HOLD` per job
held at that read, in name order by character code (DL-423). Exit 0 means
every release applied or there was nothing to release. Exit 1 means at
least one did not apply. Exit 2 means the status read failed and nothing
was sent. Read each job's result.
Repeating the sweep would send new requests. For an unknown outcome, retry
that job with the values printed for it. See the
[individual retry instructions](incident-triage.md#send-the-intervention).
