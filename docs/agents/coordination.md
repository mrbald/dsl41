# Coordinate agent work

For the operator, and maintainers running that role.
Read the [shared contract](../../CLAUDE.md) first.
Follow the maintainer track under [Documents](../../README.md#documents).
The operator runs an item after the owner approves its design file: it starts the
agents, passes paths, checks facts, commits and merges. It makes no rulings.
[Who decides what](operating-model.md) sets authority, role limits and what goes to
the owner. Acceptance belongs to [review.md](review.md); environments and gates belong
to [agent-workflow.md](../agent-workflow.md).

## Run an item

Start fresh from the approved design file. Keep its status section current: what is
running and what each agent owes. For a [small item](operating-model.md#a-small-item)
the session that wrote the design may run it. The owner keeps the seat table, which model and
stand-in fill each role, outside the repo; take every binding from it.
The implementer is the builder or the engineer, as the design file names. They are
alternatives, never stages, and work in the slice worktree.

### Start the agents

1. Give the builder or engineer the design file's path, the gate command and the
   report form, in a self-contained brief with only the history the task needs. Do
   not clone the orchestration transcript. The design file holds the rulings and what
   each supersedes; pass its path, never a restatement.
2. Choose model, effort and context mode explicitly from the seat table before any
   start; never default to inherit.
3. Reviewers start fresh. Rework resumes the implementer and the finding's raiser.
4. Run slices in parallel only when their files are disjoint. A slice that shares
   files with one not yet integrated starts from the integrated tip (DL-262).

If session constraints prevent a required review, report the conflict; do not
claim acceptance.

For a release, dispatch a reviewer pass on the release candidate against the
design files of its items. Bring the exact candidate, the reviewer's answers and the
acceptance evidence to the owner, who decides readiness and approves a tag or release.
Accepted slices alone do not establish release readiness.

### Check a handoff

The engineer's first handoff is a plan: what changes where, the tests, and any
contract or format change. Send it with the design file to the engineer's reviewer;
dispatch the build only after that reviewer accepts it. A rejected plan goes back to
the engineer with the findings file and counts as a round; a finding that the design
is wrong goes to the owner with both views ([review.md](review.md#review-rounds)).

1. Read the status, diffstat, judgment calls, unmet requirements and cited hunks.
   Check the facts: the diff stays in the allowed paths, the gate log names the
   candidate and shows a pass. Check every participant's output against the rules,
   including the operator's own output. Return a nonconforming handoff to its author.
2. Send the exact candidate, the design file and the gate log path to the assigned
   reviewers. Send a proven-false answer to the implementer as rework. Send an
   accepted pass to the merge train. For a could-not-check answer, supply what was
   missing if it is a fact within reach and ask the same reviewer again; otherwise
   bring it to the owner. A marked note goes to the owner. Keep one findings queue
   under [review.md](review.md#review-rounds).
3. Report each rule breach to the owner with the evidence and corrective action.
   Follow [Verify a change](../agent-workflow.md#verify-a-change) to decide
   whether checks must run again. Check output is evidence, not acceptance.

### Render derived files and resolve a conflict

1. Render derived files and add accepted Known-bugs lines before final checks.
   Send any code, test or contract-meaning edit to the implementer; send anything
   unclear to the owner.
2. For a merge conflict, compare both reviewed versions. Keep each text unchanged
   in its intended place and regenerate derived files. If that cannot resolve
   it, send the conflict to the implementer; what it cannot resolve goes to the owner.
3. Send the resolved merge for its own review, then run the checks its resolution
   invalidated. Follow the [workflow rules](#workflow-rules) for Git commands.

For an area the owner declares sealed, log each late finding as one line under
Known bugs in `TODO.md`, without rework. Include the raiser and round, behavior
and area; keep private paths out.
Bring a finding that contradicts release acceptance to the owner.

### Handle an unavailable seat or broken tool

[When things fail](operating-model.md#when-things-fail) sets the limits on these
steps; authority for an action comes only from the owner, the approved design file
or the [one page](operating-model.md#what-each-role-does-and-does-not-do).

1. Attach the failed invocation, partial output and availability evidence to the
   change's record. Record the stand-in from the seat table, or the seat still waiting.
2. Keep fact notes for a waiting seat under a separate heading with the operator
   as author. Mark the answer or acceptance that the seat still owes. Facts are
   not a ruling or an acceptance.
3. Stop the broken invocation and save its diagnostics. Write a separate fix
   brief and track its review and check receipts before returning the tool to
   service. List already-authorized manual steps that can proceed meanwhile.
4. For an uncertain write, query the remote candidate or operation identifier
   and attach the observed state before preparing a retry.

### Bring an item to the owner

1. Check [What only the owner decides](operating-model.md#what-only-the-owner-decides).
   Settle checkable facts within the role's access. For an unknown that needs a
   trial, propose a bounded trial and a stop condition within the existing authority.
2. Bring only the remaining owner decision, with facts and a recommendation.
   Use chat, or an authorized notification when the owner is away. Keep the
   operator on all traffic and record the owner's chat answer. Keep unaffected
   work moving while the item waits.
3. For a disagreement on meaning, send both readings and the recommendation to
   the owner. Keep breach reports explicit.

### Clean up a run

[When things fail](operating-model.md#when-things-fail) and
[What only the owner decides](operating-model.md#what-only-the-owner-decides) decide
which resources and actions qualify.

1. Make a resource inventory with run identity, ownership evidence, activity and
   shared-resource status. Save the failure records the inventory points to.
2. Check the inventory against those limits and the shared contract's delete
   approvals. Record the permitted actions, skipped resources and any owner
   decision still needed.
3. Compare live resource identities with the inventory immediately before each
   permitted deletion. Record the outcome and the evidence retained.

### Keep the main session lean

Store full findings in a scratch file; if a restricted peer can only return text,
the operator saves that report. Routine handoffs carry a ranked verdict table plus
blocker detail. The rework brief points the implementer at that file; it does not
restate findings. Mechanical agents get a report length cap in the brief. Skill loads
are the expensive context items -- budget for them, not for diff reads.

## Git workflow

- Subject to the brief's side-effect limits, the operator commits a slice once
  its gates pass and its independent review is accepted.
- Apply the owner's [standing approval](operating-model.md#what-only-the-owner-decides):
  verify accepted review, CI green on the exact candidate and nothing waiting for
  the owner, then fast-forward `main` to
  the exact candidate, the head of a pull request into `main`
  (`git push origin <candidate>:main`, never forced), without asking (DL-513).
  Then remove the pull request's worktree, local branch and remote branch, also
  without asking, the remote delete as a command of its own
  (`git push -q origin --delete <branch>`); a branch that is not merged stays (DL-517).
  Take a merge outside those conditions to the owner.
  Ask before any other push to a protected branch.
- Write a commit message for the reader of the log (DL-506). The subject is one
  sentence of at most 72 characters that says what is true after the commit. It
  starts with the id of the decision entry or `TODO.md` item the commit is
  about (`DL-503: `); a commit about neither has no prefix. The body is a few
  short lines: the rule now, the defect before, the cost or the limit. Who
  built or reviewed the change, `TODO.md` bookkeeping and test inventories go
  in the pull request. Add no trailers, including co-author trailers.
  AI attribution belongs in the single top-level README footer line.
- Push after each logically complete slice rather than batching many commits.
- The pull, staging, delete and command-timeout rules are in the shared
  contract's "Shared work safeguards". Untracked scratch here is often
  estate-derived.

## Workflow rules

1. Run the merge train with `TRAIN_RECORDS=/absolute/outside/path python
   scripts/merge_train.py`; keep `queue.json`, PR bodies and the write journal
   outside every checkout. Only the tip has a pull request. Waiting branches
   stay local and do not rebase. The train checks the server policy before
   local gates and again before landing (DL-603). It reads the classic
   protection API for strict checks, enforcement for admins and the eight
   GitHub Actions bindings in `scripts/merge_train.py`. A ruleset alone
   cannot prove these settings to the train. A missing or mismatched binding
   stops the train. For a local tip, the train rebases
   it if conflict-free (DL-442). It carries acceptance only with proof that
   the whole accepted commit range is equivalent, then reruns gates and CI.
   Unproved equivalence pauses for acceptance of the new head.
   Main requires up-to-date branches: the tip must contain the current main
   and pass gates and CI on that head and base before merging. If main moves,
   repeat this procedure for the tip only. The train lands the tip by a
   fast-forward push of its tested head to main, never forced, so main carries
   the tested commit. It then waits up to `--merged-timeout` seconds for the PR
   to read `MERGED`; on `merged-timeout`, restart the train once it does. A
   failed read of GitHub or the remote runs again, three attempts in all; a
   write runs once (DL-515). Announce parallel work before it starts and list
   it in train order.
   On `atomic-base-guard-unavailable`, report the missing protection to the
   owner. The owner controls the settings. Never remove a safeguard to land.
   On `check-unverified`, `check-runs-incomplete` or `checks-changed`, inspect
   the PR check runs and the producer on its exact commit. After resolving
   the cause, run the train again to obtain fresh evidence.
   On `rebase-conflict`, send the recorded commands to the implementer as
   in rule 7. On `rebase-review-required`, obtain acceptance and copy the
   candidate head and base from `state.json` into `queue.json`.
   On `integration-review-required`, obtain independent review of the
   resolved local commit against its base. Set `accepted_commit` and
   `accepted_base` in the entry and set `integration_reviewed_commit` to
   that head. Restart normally. Leave publication to the train.
   `rebase-ancestry-unproven` requires correcting the reviewed base or head
   and its review receipt before retrying.
   To withdraw a pending conflict, remove its entry from `queue.json` while the
   train is stopped; restart to clear its local journal state. If merely reordered,
   `pending-conflict-not-tip` requires restoring it to the tip or withdrawing it.
   Other refusals retain evidence in `state.json` and `log.jsonl`.
   After an uncertain write, inspect remote state and use `--recover` only
   when an absent new ref, absent PR, or a main without the tested head and
   a still-open PR proves no delivery.
2. One branch, one worktree, one writing agent per slice. Create worktrees
   with `scripts/worktree.sh BRANCH`. Edit the decision log and the todo on
   the tip only. Before dispatch, create an empty file for each new document the
   brief names and mark it with `git add -N PATH`. Before a branch's final gates and after each rebase: stage
   new documents, render the decision index, stage it.
3. CI runs the suite only for a change outside `README.md`, `CLAUDE.md`, `TODO.md`,
   `docs/**/*.md`, `examples/**/*.md` and `.claude/skills/**/*.md` (DL-434, DL-471); a docs-only PR merges on its docs job. Locally a
   docs-only change runs `scripts/prepush_checks.py --docs` instead of the
   suite. Other gates and reviews stand.
4. Hooks run ruff, ruff format and mypy on each edited Python file and the
   index render on each edited docs page. Install `scripts/prepush_checks.py`
   as the pre-push hook. The builder or engineer runs the gates in
   `docs/agent-workflow.md` that no hook ran over the whole tree, under the
   session rules of [Verify a change](../agent-workflow.md#verify-a-change),
   and hands in the path of the gate log.
5. Publish once per branch (DL-603). Use an unused name. The train reuses
   an exact remote match. Investigate `remote-head-changed` or
   `remote-head-stale` before taking any action. Never force a push.
   On `already-on-base`, verify prior delivery and the PR merge SHA before
   retiring the entry. Do not create a successor for landed work.
   On `successor-required`, preserve the stale published tip and its worktree.
   Use these steps for a successor.

   1. Stop the train. Reconcile any pending write under rule 1 first. If the
      old head landed, finish its recovery. Otherwise save the queue, old
      PR number, full head and base, remote identity and review evidence.
   2. Create a new local branch on the latest main. Apply the original
      range there. Resolve conflicts as in rule 7. Get independent acceptance
      for the exact replacement and integration review for any conflict.
   3. Recheck the old PR's identity and head. Close the superseded PR and
      verify it reads CLOSED with that head. If closure is uncertain, read
      it again before doing anything else. Keep the unmerged branch.
   4. With no outstanding intent, archive the old records read-only. Stop
      any automation using them. Use a fresh records directory with the
      same Git common directory, remote and GitHub repository. Put the new
      entry first and copy the waiting entries in order. Link both records
      in the handoff. Never rename an entry in an active journal.
   5. If there was a PR, include `"supersedes": {"number": 123, "branch":
      "old", "head": "FULL_OLD_SHA"}` in the new entry with its actual values.
      The train checks closure and branch identity. On
      `predecessor-unverified`, hold both branches and investigate. With no
      prior PR, omit this field. Restart normally with the new directory.
      List unmerged superseded branches and their heads for the owner's
      deletion decision. Closing a PR does not approve a branch deletion.
6. Remove worktrees with `wt remove --discard-ignored`. The deletes that need
   the owner's yes are in the shared contract's "Shared work safeguards".
7. On `rebase-conflict`, the train aborts and restores the old head. The implementer
   who knows the change runs `git fetch`, then `git rebase --autostash origin/main`
   in that worktree. It resolves and inspects each conflicting commit, or reports
   the conflict to the operator, which brings it to the owner. The operator may apply
   only the mechanical
   [conflict procedure](#render-derived-files-and-resolve-a-conflict). In a later command, run
   `git diff --check` and, for Markdown, `uv run pytest -q
   tests/test_docs_hygiene.py`. Stage explicit paths after both pass. Run
   `git diff --cached --check` before each `git rebase --continue`. After the
   rebase finishes, keep the result local and obtain integration-delta
   review before resuming under rule 1. Never edit `state.json` to adopt a remote head.
8. Read the failed CI step and retain its evidence. The change's implementer writes
   the diagnosis of an infrastructure transient; the operator then reruns once:
   `gh run rerun ID --failed`. Bring an unexplained failure to the owner. Trace a reported pre-existing failure to its first
   failing revision; neither a stamp nor a later green run closes it. Split a test
   file over five minutes on one worker when its tests can run apart.
9. A document rewrite runs `scripts/doc_deps.py` as
   [Your task](../agent-workflow.md#your-task) says.
10. Call Codex CLI peers through `scripts/peer.sh`, and other clients, as
    [Peer review](#peer-review) says.

## Client setup

Project client defaults live in `.codex/config.toml` and
`.claude/settings.json`. The owner's seat table, kept outside the repo, owns
model and effort selection. Pass both explicitly; defaults may serve another role.
Codex loads project configuration only in trusted projects.
Check effective model and effort after a CLI or model upgrade.
Launch flags, environment, user settings, and managed settings may affect them.
The operator records each role's selected model and effort, plus returned
identity when exposed.
If identity is not exposed, record that gap; selection is not server verification.
Do not silently substitute another model if the requested one is unavailable.

## Peer review

Use the owner's seat table and [required review passes](review.md#required-passes).
Follow [Review rounds](review.md#review-rounds) for rework and escalation.

Keep scratch files outside the checkout when they may contain private context.
Start each brief with `Role: <role>`. Name the task, role guide, evidence paths,
exact artifact, allowed paths, side effects, required platforms and gates, and a
short report limit. Pass the path of the approved design file, which holds the
rulings and what each supersedes.
Keep routine peer replies under 500 words unless a blocker needs more.
Exchange issue identifiers and changed conclusions rather than repeating the plan.
Group findings by root cause, not by each symptom.
The reviewer reads the diff against the design file and the contract. A disagreement
on meaning goes to the owner with both views, the findings and the relevant evidence.

Agree on material decisions and the exact artifact version, recorded by commit
or file hash. Continue on open issues while a useful check or new evidence exists.
If discussion repeats, obtain the missing fact or identify the user tradeoff.
Silence, a failed invocation, and a timeout are not agreement.
Agreement complements tests; it does not replace them.

Every brief says "call no other model". Run from the repository or the slice's
worktree. Set `PEER_MODEL` to the bound model's CLI identifier and `PEER_EFFORT`
to its bound effort for each invocation. Set `PEER_TIMEOUT` in seconds from
the brief and size it to the task; a timeout is not a verdict. Take any additional reviewer's binding
from the owner's seat table. Do not infer either value from an earlier run.

For a read-only Claude peer, put the complete brief in a scratch file:

```sh
claude --print --model "${PEER_MODEL:?set from role binding}" \
  --effort "${PEER_EFFORT:?set from role binding}" --permission-mode manual \
  --tools 'Read,Glob,Grep' --strict-mcp-config \
  --no-session-persistence --output-format json < brief.md > review.json
```

Check the returned identity when exposed. Do not infer settings loading from
memory loading.
The restricted tool list excludes skill invocation; add `Skill` only when needed.
If the brief names evidence outside the checkout, grant that specific directory
with `--add-dir`; permission denials are not review findings.
If reusing a peer session matters, omit `--no-session-persistence` at creation
and resume the returned session ID for rework.
Keep raw logs in scratch; pass the verdict and relevant evidence to the operator.

For a read-only Codex peer, choose a fresh output directory:

```sh
review_dir=$(mktemp -d)
scripts/peer.sh "${PEER_MODEL:?set from role binding}" brief.md "$review_dir/review" "${PEER_TIMEOUT:?set from the brief}" \
  --effort "${PEER_EFFORT:?set from role binding}" --sandbox read-only
```

The wrapper writes `.jsonl`, `.err`, `.thread` and `.md` files at the output
prefix. Choose a unique scratch prefix for each pass. A verdict requires exit 0;
a partial message from a failed run is not a verdict. After a timeout, confirm
children have stopped before reusing the worktree.
Record the selection and any returned-identity gap, as Client setup says.
Brief it for targeted probes of the change under review.
It runs no full test suite unless the brief asks.
For rework, pass `--resume THREAD` using the thread ID written by the wrapper.
Keep passing the bound effort explicitly; the wrapper refuses a call without `--effort`.
Keep existing permission controls. Do not bypass them to make a peer run succeed.

For a Codex builder or engineer, put the complete brief in a scratch file:

```sh
build_dir=$(mktemp -d)
scripts/peer.sh "${PEER_MODEL:?set from role binding}" brief.md "$build_dir/build" "${PEER_TIMEOUT:?set from the brief}" \
  --effort "${PEER_EFFORT:?set from role binding}" --sandbox workspace-write
```

Run from the checkout or worktree the slice owns.
The brief names the allowed paths and the gates to run, as for a peer.
A slice that runs containers passes `--sandbox containers` instead: workspace writes plus
network, so podman, docker and uv work. Inside it, set `UV_CACHE_DIR` under `/tmp`. Apple
`container` stays refused; use podman for a Linux cell.
Resume the same implementer for rework. If the sandbox blocks a required gate,
record the blocked command and request the needed access through the client's
permission controls.

## Keep context useful

Put stable requirements in the shared root and occasional procedures here or
in a skill. A short useful document does not need another routing layer.
Do not copy vendor system prompts or generate a repository map already available
from the files. Keep audit reports and session history out of startup context.
Keep operating rules in their owning git guide; memory holds pointers, private
facts and evidence. Leave private tooling recipes to their own reviewed slices.

Report outstanding work against the current goal, in severity order. Leave
parked work out unless asked. Final handoffs use Result, Done, Running, Needs
you and Next, omitting empty parts; answer a direct question first. Tag unresolved
items as needs-owner, checkable or needs-trial before routing them.

Treat tool-output filters such as RTK as optional local tooling.
Check exit codes, warnings, collection counts, and skipped tests against raw output.
Use raw output for file-by-file hygiene review and whenever a filter hides evidence.
Command-output byte savings are not whole-session token or cost savings.

Revisit the setup after a repeated failure, a model/harness upgrade, or a failed
loading check. Record evidence before adding another standing instruction.
