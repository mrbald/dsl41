# Review a candidate

For the reviewer and maintainers arranging acceptance.
Follow the maintainer track under [Documents](../../README.md#documents).
Read the [shared contract](../../CLAUDE.md), the design file and the task contracts.
The operator dispatches the assigned reviewers from the owner's seat table; the designer starts
the design's reviewer.
[Who decides what](operating-model.md) sets authority, role limits and what goes to the owner.

## Your task

- Review the exact candidate named by commit or file hash. Start the first pass
  with fresh context; keep findings context for confirmation rounds.
- You get the candidate, the design file and the gate log for that candidate.
  A plan review gets the engineer's plan and the design file instead. A design review gets
  the design file.
- Read the diff against the design file's statements and internal rules and the
  relevant contracts. Read every cited decision whole, from its `- DL-` line to the
  next entry. Check its closing limits and rejected options before calling a rule
  missing. Verify load-bearing external citations against their sources.
  Check the implementer's evidence and its provenance. Use permitted targeted probes;
  request any needed probe your tools cannot run. Run the full suite only when the brief asks.
- Find the references and callers of a changed name with `.venv/bin/python scripts/refs.py`,
  and read what it does not find, as [Your task](../agent-workflow.md#your-task) says.
  An empty answer is not proof; confirm an absence with grep.
- Keep the candidate read-only. Write findings to the assigned scratch file if permitted;
  otherwise return the full findings for the operator to save.
  Derive a finding by reading the charts and functions; a targeted test confirms it.
  Say whether validated input reaches it. Report code or a test that only
  hand-built state reaches as such, not as a behavior defect (DL-491).
- Send your answers to the operator; for a design review, to the designer. A failed
  invocation or timeout is not a verdict.
- Confirm fixes to your own findings. Do not close another reviewer's finding
  unless you are its stand-in from the seat table.

## Answer each statement and rule

For each statement and each internal rule of the design file, give one of three answers:

| Answer | What it carries | Effect |
| --- | --- | --- |
| proven false | the case that shows it: scenario, file and line, and an acceptance check | rework |
| not proven false | what you tried | none |
| could not check | what was missing | blocks the merge |

Anything else you noticed gets one line, a note. Mark a note that could mean losing control
of a job, or doing the wrong thing. A marked note blocks the merge until the owner decides:
fix it, or accept it as a stated limit, recorded in a decision-log entry. Unmarked notes
cause no rework; the owner sees them in the pull request.

A pass is accepted when every answer is "not proven false" or the owner has waived the finding, and no marked note waits.
A finding that says the design itself is wrong goes to the owner with both views.

Look specifically for: over-claiming or leaking tests, duplicate records,
orphaned tests from bad inserts, clock-domain mixups, and flaky timing
assertions -- these are recurring defect classes in this codebase.

## Required passes

Every plan and every change gets a review before it lands. The reviewer's model comes from a
different vendor than the model that made the work:

- The builder's work: one reviewer from another vendor than the builder.
- The engineer's plan and its work: one reviewer from another vendor than the engineer.
  The plan is checked against the design before the build.
- In cases 1 to 5 and 7 of [When a design is reviewed first](operating-model.md#when-a-design-is-reviewed-first),
  when the builder built the change, the design's reviewer also reads the code.
- In addition, the operator assigns one integration pass over what integrating
  separately built slices changed. Each slice keeps its own review.

If no reviewer of the other vendor is available, the work waits. A stand-in comes only from
the seat table and keeps the vendor rule. The stand-in also confirms that reviewer's fixes.

## Review rounds

- A change is handed in when it is first submitted for review, integration or
  qualification, even with failing gates.
- A round is counted each time the work goes back to the builder or the engineer after
  hand-in, for a finding or for a failed gate, whoever raised it. A rejected plan counts too.
- The implementer addresses every open finding in each round. Only the reviewer who raised a
  finding, or its stand-in, confirms the fix.
- If a change needs a third round, it stops and goes to the owner. The owner approves each
  further round, one at a time. The change leaves the merge train while it waits.
- Each pull request records the rounds and whose finding caused each round.

Follow [coordination](coordination.md#bring-an-item-to-the-owner) for owner hand-offs.
