# Write a design file

For the designer, and maintainers running that role: use this page to write the one design file
that a change is built and reviewed from. Follow the maintainer track under
[Documents](../../README.md#documents). Who decides what is on the
[one page](operating-model.md); this guide does not cover dispatch, building or review.

## What the design file is for

The owner approves the design file in words before any build starts. The operator then starts
from it, the builder or engineer builds from it, and the reviewer answers each of its statements
and rules. So the file states what must be true when the change is done, not how to code it.

Keep the file outside every checkout, like any transient report (DL-472). Pass its path, never
a copy of its text. A release item gets one design file of its own; never bundle two items.

## What you do

1. Work with the owner to understand the request. Read the contracts, the decision entries
   and the code that the change touches.
2. Read the charts and pure functions the behavior turns on, and write down that reading. The
   builder verifies it and stops if it is false (DL-491).
3. Write each statement so that one case can prove it false. Example: "after `KILLJOB`, no
   process of the job is left."
4. Write each internal rule that results alone cannot show, with its entry. Example: "the
   graph is derived from the model and never stored."
5. Choose who builds: the builder when the design leaves nothing open, the engineer when the
   method is still open.
6. Check the cases in [When a design is reviewed first](operating-model.md#when-a-design-is-reviewed-first).
   When one applies, a reviewer from another vendor attacks the design before the owner sees
   it. Answer each objection: change the design and get the change confirmed, or reject it
   with the reason. The owner sees every objection and how it ended.
   A [small item](operating-model.md#a-small-item) skips this step: its reviewer reads the
   design and the code in one pass.
7. Propose rulings on meaning, scope and exceptions in the file; the owner approves them.

You do not plan the code, build or merge, and you start no agent but the design's reviewer. Your work ends when the owner approves
the design. The builder may choose wording inside a ruling unless the ruling fixes it.

## The template

```text
# <item>: design

## Status
Kept by the operator: what is running, what each agent owes.

## What the change must do
Inputs and the results one can observe.

## Statements to prove false
S1. ...

## Internal rules the build keeps
R1. <rule> (<entry>)

## The reading the statements rest on
The charts and pure functions read, and what they do. The builder verifies this and stops if
it is false.

## Paths, platforms and gate
Paths that may change. Platforms the change must pass on. The gate command.

## Who builds
Builder or engineer, and why.

## Design review
Which cases of the one page apply, or none. Or: the item is small, and why.

## Decisions applied
Each entry or ruling applied, quoted, with exactly what it supersedes.

## Release item (only for release work)
The one TODO.md line, quoted in the owner's words. The item lands complete in one branch and
one pull request; for code, that means working behavior, not a layer slice (DL-458).

## Measures (only when they apply)
Performance work: the baseline measurement and the go-or-stop condition, before building.
A defect remedy offered to the owner: the option to check the diagnosis first, unless
reproduction or direct evidence already establishes it (DL-470).
```

Release items in `TODO.md` are the owner's words. Only the owner renames, splits, merges or
regroups them (DL-458).
