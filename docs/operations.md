# Operate an estate

This page helps the person who owns an estate's go-live and daily running write the
site's operating procedure, so that nothing the engine does on a change or a release
comes as a surprise; the mechanisms are in [deploy.md](deploy.md), which also owns
install, start and recovery. The rest of the track is under **Operator** in the
[README's Documents section](../README.md#documents).

## Decide how changes reach the engine

The engine applies what the estate files say. It does not know what a change was
meant to do, who approved it or whether now is a good time. That is the site's change
procedure. Write it down before the first production day, with answers to these
questions.

- **Files.** Where do the estate files live, who may change them, and who reviews a
  change? `reread` and `update` read the launch config's current files and need the
  ops tier ([access model](access-model.md#1-the-model), DL-463, DL-567).
- **Checks.** What must pass before a change is applied? `lint` and `rehearse` print
  every finding ([start the estate](deploy.md#start-the-estate), DL-483). `reread`
  adds the engine's view: changed jobs, findings and the running jobs an update would
  stop. Decide which findings block (`[lint] refuse`).
- **Timing.** An update stops the running jobs it names and applies all its changes
  together, once every stop is finished (DL-522). While it waits, it launches no job it
  names: added, changed and removed jobs (DL-527). It never restarts a box: an update that
  changes box membership is refused `tree_active` while it would stop a job or a job of a
  touched box tree is queued, starting, running or has a process left (DL-559). Name the
  windows for an update, and what you do when `reread` exits 1 (running jobs would stop,
  or it forecasts a `tree_active` refusal). A finding that would refuse the update at its
  preparation, such as a host-setting edit, is printed and does not change the exit status.
- **New jobs.** Live at once, or held in the JIL with `status: ON_HOLD` and released by
  a named person? A `status:` line seeds the hold, ice or noexec flag, or a SUCCESS,
  FAILURE or TERMINATED status with no run, when the job's row is made: on a root's
  first start and on a job an update adds. It is never applied to a job an update
  keeps, so a hold an operator released stays released (SEM-24, DL-531, DL-561). To hold or release a job that exists, use `sendevent`
  ([send the intervention](incident-triage.md#send-the-intervention)).
- **New globals.** An `insert_global` seeds its value on a root's first start, and at an
  update that adds it while the global has no value. A value set by hand before the update
  stays. An update sets nothing for a global both estates declare, even when the value
  changed or the global was deleted, and a restart sets nothing either. Set those with
  `sendevent SET_GLOBAL -G NAME=value` (SEM-08, DL-579).
- **State outside the files.** Holds, ice, noexec flags, globals and statuses set by
  hand live in the run root ([the fresh-root list](deploy.md#upgrade-the-engine)).
  An update keeps completed statuses and holds of retained jobs whose runs it does not
  restart (step 5 of the fixed-path variant in
  [Upgrade the engine](deploy.md#upgrade-the-engine)). Decide how the site records
  this state and when it takes [a backup](deploy.md#take-a-backup-for-restore).
- **Going back.** No command applies a previous configuration. Going back means
  restoring the previous files and running `reread` and `update` again. That is an
  update like any other: it stops the running jobs it names (DL-522). It cannot
  un-stop a run (DL-424) or undo what a job did outside the engine.
- **Notice.** Who is told before an update that stops jobs, and after it?

An edit of only the `status:` line of a job that stays in the estate is not a reason to
stop it (DL-533). The update records the new line, stops nothing for it and sets no flag
or status for it, so a running job runs on. `reread` and `update` show the line
with that note and count such jobs on their own, as `status line only`. A box whose
own edit is its `status:` line and whose members change is the exception: `reread`
counts it as changed (membership) and `update` counts it under `status line only`, and
each command's counts add up to its jobs. The line takes
effect when the job's row is made again: on a fresh root, or when a later update adds
the job back. To hold or release the job now, use `sendevent`. For a line to or from
SUCCESS, FAILURE or TERMINATED the row says that the line is a seed and the update leaves
the live job as it is. A flag is changed with its own `sendevent` event and a status with
`sendevent CHANGE_STATUS`. Either acts on the job as it is now and can start it or the jobs
that wait on it, so look at the job's current state first (DL-561). Such a job inside a box
whose members the update changes counts as any member of that box: if it runs, the update
is refused (DL-559) ([reload a changed estate](deploy.md#reload-a-changed-estate)).

## Release a go-live that loads every job on hold

A go-live may load every job with `status: ON_HOLD` and release the holds by hand.
Taking an idle manual job or box off hold leaves it ready for a later STARTJOB.
This applies to a top-level command job or box with no schedule, start condition
or pending start. Release keeps its status and run number. An explicit start
of a manual box then starts eligible members (SEM-10, SEM-21, DL-599).
A top-level file watcher can start watching on release even without a schedule.

A job whose start condition holds can start on release. A scheduled job starts
through the schedule gate if a tick during the hold armed it. Releasing a held
member of a running box can let it start. A queued job returns to the queue scan
(SEM-21, DL-50, DL-54).

Complete the [recovery procedure](authoring.md#62-write-every-job-to-survive-interruption)
before releasing an interruption hold. A released job can start if its gates
admit it. For an idle manual job with no pending start, send STARTJOB when a new
run is safe.

`dsl41 off-hold-all` sends one `OFF_HOLD` per job on hold at its status read
(DL-423). Run `dsl41 off-hold-all --dry-run` first to list the jobs and
`dsl41 query status --brief` to inspect them. Use `sendevent OFF_HOLD --job NAME`
for individual releases if a job must stay held or the release order matters.
The sweep goes in name order by character code.
See [send the intervention](incident-triage.md#send-the-intervention) for
the sweep's exit codes and retry instructions.
