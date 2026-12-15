# dsl41 (codename)

[![tests](https://github.com/mrbald/dsl41/actions/workflows/ci.yml/badge.svg)](https://github.com/mrbald/dsl41/actions/workflows/ci.yml)
[![vulnerabilities](https://github.com/mrbald/dsl41/actions/workflows/audit.yml/badge.svg)](https://github.com/mrbald/dsl41/actions/workflows/audit.yml)
[![secrets](https://github.com/mrbald/dsl41/actions/workflows/secrets.yml/badge.svg)](https://github.com/mrbald/dsl41/actions/workflows/secrets.yml)
[![PyPI](https://img.shields.io/pypi/v/dsl41)](https://pypi.org/project/dsl41/)
[![Python](https://img.shields.io/pypi/pyversions/dsl41)](https://pypi.org/project/dsl41/)
[![license](https://img.shields.io/badge/license-AGPL--3.0%20%7C%20commercial-blue)](LICENSING.md)

dsl41 is a migration compiler and a runner for AutoSys job estates. It reads
JIL, lowers it to a semantic IR, lints it, draws its dependency graph, and
proves two catalogs equivalent. A Python DSL builds catalogs, and a
decompiler turns JIL into that DSL. The runner executes an estate under
AutoSys semantics on a wall clock or a virtual clock. It has a control
socket, a terminal UI and access roles. Jobs are tethered to the engine.

## Documents

Each document is written for a named reader ([docs/writing.md](docs/writing.md),
DL-405). Pick your track. The architect's track supplies background for the other four.

**Packager**: build and install the runtime package and the site's service
configuration (DL-439). The project supplies reference guidance and a reference
implementation. A site may adapt and repackage them for its Python runtime requirements.

1. [Install](#install) - the runtime package, Python requirement and optional UI dependency
2. [docs/deploy.md](docs/deploy.md) - the reference installation, release venv and service configuration
3. [Example unit](examples/nightbank/deploy/dsl41-engine.service) and [main config](examples/nightbank/deploy/dsl41.toml) - the reference implementation to adapt for the site
4. [Rehearse the reference RPM upgrade](docs/deploy.md#rehearse-the-reference-rpm-upgrade) - build and test the state-29 upgrade on Rocky 8

**Operator**: start, watch and recover the engine; incidents.

1. [docs/deploy.md](docs/deploy.md) - install the main config, application inputs and unit; start, drain, update, recover and drill one Linux engine
2. [docs/operations.md](docs/operations.md) - write the site's operating procedure for changes and for a go-live that releases holds by hand
3. [docs/incident-triage.md](docs/incident-triage.md) - diagnose jobs and attempts, send a checked intervention, and collect evidence with the engine up or down
4. [examples/nightbank/README.md](examples/nightbank/README.md) - prepare a synthetic training night, rehearse it, and run its incident workers
5. [examples/file_processing/README.md](examples/file_processing/README.md) - inspect storage, repair it, recover interrupted work and follow the stop/resume exercise
6. [docs/nav.md](docs/nav.md) - inspect dependencies and box membership from estate files; use triage for the active engine catalog
7. [examples/snapshots/README.md](examples/snapshots/README.md) - inspect offline observations on the Nightbank and fulfilment graphs; convert a bounded AutoSys summary table

**Job author**: write an estate in JIL or the Python DSL, or bring an existing one in, and get it accepted.

1. [docs/authoring.md](docs/authoring.md) - write or import an estate, check the candidate inputs, and hand the estate to the operator for rollout. Covers jobs that can be interrupted.
2. [Check the estate](docs/authoring.md#4-check-the-estate) - lint, rehearse and inspect the dependency graph
3. [DSL -> JIL (build)](#dsl---jil-build) - build a Python estate. The [file-processing exercise](examples/file_processing/README.md#1-variables-the-estate-and-the-first-deliveries) generates JIL with its own Python command.
4. [JIL -> DSL (decompile)](#jil---dsl-decompile) and [Prove two catalogs equivalent](#prove-two-catalogs-equivalent) - bring an existing estate in and check a rewrite
5. [examples/README.md](examples/README.md) - choose a worked estate: file archival and processing, or fulfilment carrier reconciliation; [workflow setup](examples/workflows/README.md) is shared by fulfilment and [media publication](examples/media/README.md)
6. [docs/deploy.md#reload-a-changed-estate](docs/deploy.md#reload-a-changed-estate) - the operator's adoption procedure for the checked candidate; authoring defines replacement and hold outcomes
7. [Architect references](#architect-references) - the meaning of JIL, simulation limits and statement syntax

**Architect**: the design and the implementation.

1. [docs/architecture.md](docs/architecture.md) - the v2 engine map and contract routes; [docs/glossary.md](docs/glossary.md) - the vocabulary; [block cards](docs/blocks/README.md) - component references
2. [docs/runner-design.md](docs/runner-design.md) - execution, durability, recovery and the built served TUI (§11); [docs/ir-design.md](docs/ir-design.md) - AST, IR-F, IR-G, oracle and equivalence; [Implementation memo](#implementation-memo) - the compiler side and source map
3. [docs/state-machines.md](docs/state-machines.md), [docs/job-chart-lifecycle.md](docs/job-chart-lifecycle.md) and [docs/chart-lifecycles.md](docs/chart-lifecycles.md) - the generated views of every declared chart
4. [docs/decision-log.md](docs/decision-log.md) - the decision authority, indexed by [docs/decision-index.md](docs/decision-index.md); [docs/risk-map.md](docs/risk-map.md) - known limits and evidence pointers, without a current coverage measurement
5. [Architect references](#architect-references) - semantic and protocol contracts; qualification evidence belongs to the maintainer track

**Maintainer**: contribute code or documents, or run an agent that does.

1. [CLAUDE.md](CLAUDE.md) - role and task routes; [docs/agent-workflow.md](docs/agent-workflow.md) - setup, required checks and implementation handoff; [role guides](docs/agents/operating-model.md) - who decides what, and the designer, operator, builder and reviewer guides
2. [docs/writing.md](docs/writing.md) - reader rules; [docs/cli-tui-qualification.md](docs/cli-tui-qualification.md) - source, installed and display evidence and its limits; listing checks does not establish a passing qualification run
3. [docs/live-instance-runbook.md](docs/live-instance-runbook.md) - probe a live AutoSys instance to settle an open semantic question
4. [docs/citation-index.md](docs/citation-index.md) - resolve reference tokens, including excluded namespaces, or register a namespace
5. [Make a release](#make-a-release) - verify, build, rehearse and publish a package
6. [Integration testing](docs/integration-testing.md) - select, run and extend v2 regression coverage and its assertion inventory; [DST drill](examples/dst-drill/README.md) - clock changes; [Nightbank drill](examples/nightbank/deploy/DRILL.md) - installed service checks and limits
7. [Architecture follow-ups](TODO.md#maintenance) - proposed work under FEAT-12; acceptance remains open

### Architect references

[docs/autosys-semantics.md](docs/autosys-semantics.md) defines the meaning of JIL;
[docs/simulation-coverage.md](docs/simulation-coverage.md) lists what simulation models,
refuses or assumes; [docs/jil-statement-syntax.md](docs/jil-statement-syntax.md)
defines the statement scanner and fidelity rules. Job authors use these as references.

The runner's frozen protocol references are
[docs/control-protocol.md](docs/control-protocol.md),
[docs/wrapper-protocol.md](docs/wrapper-protocol.md),
[docs/protocol-evolution.md](docs/protocol-evolution.md),
[docs/access-model.md](docs/access-model.md),
and [docs/statechart-engine.md](docs/statechart-engine.md).
The architect pages above link the relevant sections.

## Status

The compiler and the runner are built and tested. The items that are
specified and not built, and the open questions, are listed under
[What is not built](#what-is-not-built). The UC backend, the period
boundaries and the release train are retired in 2.0.0.

## Install

```sh
pip install dsl41          # the compiler and the headless runner
pip install 'dsl41[ui]'    # adds the terminal UI and `serve`
```

Run `dsl41 --version` to check the installed version.

Python 3.12 or newer. In a checkout, run `uv sync --frozen --extra dev`,
then `uv run dsl41 --help`.

## CLI

There is one entry point, `dsl41`. Run `uv run dsl41 --help` in a checkout,
or install the package and run `dsl41`. When a command accepts multiple JIL
files, they form one catalog. The files may include `autocal_asc` calendar exports
(`calendar`, `cycle`, `extended_calendar` and `ext_calendar` statements)
next to job definitions.

Exit codes: 0 is success or clean. 2 means the input never reached the
tool: an unreadable file, a JIL parse error, a lowering refusal, or a
preflight refusal. Findings exit 1: `lint`, `equiv`, a failed `decompile` check, and a `build --check` difference. A mid-run engine
failure in `run` or `rehearse` exits 1 as well. `minify` refusals and a
`rehearse --check-cadence` deviation exit 3. The control verb `sendevent`
reports 0 for applied, 2 for refused, 3 for rejected and 4 for outcome unknown.
On 4, re-read the target first. Any retry repeats the same arguments with
the printed `--request-id`, `--expect`, `--baseline` and `--claimed-actor`.
Follow the [intervention guide](docs/incident-triage.md#send-the-intervention)
for the retry identity and retention rules. Each verb's `--help` states its own
exit codes.

Lowering refuses unknown attributes (DL-07). `--permit-unknown` carries them
verbatim where the command offers that option. `minify` refuses what it cannot
classify. On JIL input, `-p/--properties` resolves `~{$NAME}~` placeholders
before parsing. Use the [main config](docs/authoring.md#6-hand-over-for-rollout)
to bind properties for rollout.

Lowering refuses a job name containing `/` or a NUL byte, or equal to `.` or `..` (DL-494).
Lowering reads a job's name without surrounding closed block comments and refuses a comment with name text on both sides (DL-495).
A marker glued to the name (`j/* c */`) opens no comment and stays part of the name, which DL-494 refuses for its `/`.

### Resolve estate templating

```sh
dsl41 resolve jobs.jil.tpl -p env.properties -o jobs.jil
```

Estate JIL often contains `~{$NAME}~` placeholders that an external
properties mechanism replaces before the scheduler sees the text. `resolve`
does that step. It reads `KEY=VALUE` properties files; later files override
earlier ones. Resolution is an order-independent fixpoint. An unresolved
token is an error, unless `--permit-unresolved` leaves it verbatim. The
compiler core never models templating.

### Lint a catalog

```sh
dsl41 lint jobs.jil globals.jil            # errors fail (exit 1)
dsl41 lint --strict jobs.jil globals.jil   # warnings fail too
dsl41 lint --timezone America/New_York jobs.jil   # base zone for L023
```

The rules are L001-L025 and `known-unsupported`: IR-F rules, truth-table rules, graph rules over the
derived graph, dangling-name rules, and warnings for attributes with no runtime effect.
`--strict` and `refuse = "warn"` fail on the `known-unsupported` warning; remove the attribute,
or suppress the code with `--suppress known-unsupported` or `lint.ignore = ["known-unsupported"]`.
`--strict` is the migration gate: an
estate brought in under
[authoring §5](docs/authoring.md#5-bring-an-existing-autosys-estate-in)
always lints with it, and a site may require it for every estate.

L023 warns when a DST change moves, drops or doubles a schedule time of the
job's zone, and prints what the runner does. A job's own `timezone` decides the zone, else `--timezone` (UTC by
default, as in `dsl41 run`); `--timezone-map` supplies a site alias table.

### Visualize the dependency graph

```sh
dsl41 viz jobs.jil -o graph.md             # Markdown report of Mermaid charts
dsl41 viz --direction TD --collapse-threshold 20 jobs.jil
dsl41 viz --elk jobs.jil                   # ELK layout (VS Code; GitHub ignores it)
dsl41 viz --elk --fixed-scale jobs.jil     # uniform chart scale (no fit-to-width)
dsl41 viz --format chart jobs.jil          # one bare Mermaid chart, no report
dsl41 viz --format html jobs.jil -o graph.html     # self-contained page, offline
dsl41 viz --format html-chart jobs.jil -o chart.html  # that chart as a page
dsl41 viz --format explore jobs.jil -o lens.html   # navigation page, offline
```

`--format` picks one of five outputs: `report` (the default), `chart`,
`html`, `html-chart`, or `explore`. The shaping options
(`--collapse-threshold`, `--direction`, `--include-singletons`, `--elk`,
`--fixed-scale`) apply wherever the chosen format can deliver their effect.
Where it cannot, the command exits 2 and names the reason; `explore`
delivers all but `--fixed-scale`.

The report shows each independent workflow as its own chart, largest first.
A legend and appendices list everything the charts omit: standalone
admin-wrapper jobs (charted with `--include-singletons`), assumed-edge
assumptions, redesign flags, OR shapes, and cycles. Boxes are subgraphs.
Edges carry their E/A/R migration class as solid, dashed, or thick red
arrows. File watchers and schedules are marked as triggers. Mutual
exclusions appear as lock links or as a shared lock hub. A box with more
direct members than the collapse threshold (default 12) folds into one
node. Any Mermaid renderer works. `--fixed-scale` adds frontmatter that
stops renderers from fit-to-width scaling each chart differently.

`--format chart` emits the whole estate as one bare Mermaid chart for
mermaid-cli or a live editor. `--format html` writes the report as one
self-contained page of about 5 MB, with mermaid and ELK embedded (see
THIRD_PARTY_LICENSES). Charts render in the browser at uniform scale with
pan and zoom, offline, from `file://`. `--format html-chart` writes the same
page around the whole-graph chart alone, with the legend and without the
appendices.

`--format explore` writes an interactive map of the whole graph, about 2 MB,
with cytoscape, ELK, an expand-collapse extension, and a customElements
polyfill embedded (see THIRD_PARTY_LICENSES). It is a navigation aid for
large estates; the report stays the artifact of record. What the page does:

- Click a node or an edge for its full annotations. The details panel shows
  a job's condition text and its AND/OR tree.
- Node bodies have bounded sizes by kind. Short captions sit below nodes in
  LR layouts and beside them in TD layouts. Expanded boxes keep their title
  bands. View's Labels offers Adaptive (the default) and Always. Adaptive
  hides small captions when zoomed out; selected captions stay opaque.
  Hovering or inspecting a node shows one full name in a callout. Name
  attention changes no layout, routes, lock placement, or Fit bounds.
  Condition, self-lock, and folded-member marks stay on the body.
- Snapshot imports local JSON observations. The minimum shape is
  `{"nodes":{"ID":{"state":"arbitrary string"}}}`. Catalog jobs and external
  nodes match their exact emitted IDs; details shows an external ID when it
  differs from its displayed name. Locks and edges are ineligible. Optional
  top-level and node metadata remain arbitrary JSON, shown as text.
  Native `JSON.parse` uses the last duplicate key at every level; producers
  must emit unique keys. Empty and whitespace states remain exact supplied
  values, distinct from missing observations. State labels use JSON strings.
  Replacement validates every entry before publishing, drops omitted entries,
  and accepts an empty `nodes` object. Invalid input keeps the prior snapshot.
  Browser JSON parsing and text-display limits apply; input that cannot be
  displayed is rejected before replacement.
  Clear and a new file selection invalidate pending reads and errors.
  Generic marks supplied observations neutrally. Optional AutoSys display
  recognizes a small set of literal codes/names with fixed glyphs and tones;
  unknown states stay neutral. Box marks show only their own supplied state.
  Hover and details show coverage of descendant non-box catalog jobs.
  Details also lists raw-state counts. Nested box scopes overlap and must not be summed.
  Snapshot finds raw states or missing catalog observations. Only its explicit
  Select/Highlight actions reveal, expand or fit matches. Import, Clear,
  display, visibility and filtering preserve the graph and its route cache.
  Hiding observations suppresses their canvas/callout/details annotations
  while keeping data inspectable in Snapshot. Unknown and ineligible IDs
  stay inspectable there. The page performs no network access or live polling.
- Boxes collapse to one node and expand again: double-click, the corner cue,
  the right-click menu, or Show's "collapse all boxes" and "expand all
  boxes". `--collapse-threshold` folds the over-threshold top-level boxes
  after the first layout; without it nothing folds. A collapse or an expand
  runs no layout, so the rest of the picture stays where it is.
- Navigation has three independent layers. The selection is built by
  clicking, by a substring find that selects or highlights every match, or
  by walking a node's or the selection's fan-in or fan-out, direct or
  transitive, both cones, or neighbours, from the right-click menu or the
  Select menu. The highlight is sticky and survives clicks, hiding, and
  folding. Visibility is "show only selection", "hide selection", and
  "show all".
  Multiple Find matches also appear as full-name buttons in the details
  panel. Each button selects and inspects that exact match and fits it.
- Shift+drag (or ctrl or cmd) on the background adds a region to the
  selection; plain drag pans. Escape closes an open menu or panel, else
  empties the find field while typing there, else clears the selection.
- View's Edge style offers ELK routes (the default), Orthogonal, and Bezier.
  Single Bezier connections are direct lines; parallel connections curve
  apart. Switching styles keeps node positions, pan, and zoom.
  ELK routes use the layout's bend points and separate connection ports.
  Moving, hiding, revealing, or folding nodes expires those routes and
  temporarily uses Orthogonal paths. Arrange refreshes them. Locks stay
  straight, and ancestor/member edges stay Bezier. The bottom status shows
  routed and fallback counts, or an Arrange action when routes expire.
  A failed layout releases the controls and offers Arrange to retry.
- The toolbar holds Find and its two match actions, fit, arrange, the
  Select, Show and View menus, and Snapshot; Help sits on the title row.
  Select holds the walks, "select highlighted", "clear selection" and
  "trace through boxes". Show holds the visibility and highlight actions,
  "collapse all boxes", "expand all boxes" and "locks". View holds "fit
  selection", Edge style, Labels and "arrange after hiding". A pick acts
  and closes the menu; Escape or a click outside closes it without
  touching the graph. The arrow keys, Home and End move in a menu, and
  Enter or Space picks. Snapshot and Help open panels; Close, Escape, or
  an outside click dismisses one. Help lists the catalog totals, the
  gestures, and the legend. The bottom status shows counts, a
  fit-to-selection button, and operation feedback. A feature that fails
  to load shows a persistent notice.
- Every operation over the selection has a toolbar button or a menu item,
  so the page works where the right-click menu plugin cannot load. The
  right-click menu uses the Select menu's words. An item is disabled
  while the layer its operation reads is empty.
- Dragging a selected node moves the whole selection. Otherwise nodes move
  only when a layout runs: at load, on "arrange", or after a hide operation
  when "arrange after hiding" is on (it is off by default). There is no undo.
- "Trace through boxes" (on by default) makes walks follow box semantics: a
  member's fan-in adds every enclosing box and what gates it, its fan-out
  adds what an enclosing box's completion releases. Off, walks follow the
  condition edges alone.
- Incoming arrows are an AND unless the job carries the badge ∨. Then each
  alternative's arrows are hollow, are coloured together when the job is
  clicked, and a label names the alternation where it groups several arrows.
  A bare `n()` is a lock: it draws no arrow and appears in the condition
  tree.
- Locks are drawn and can be switched off. A mutual exclusion is a dotted
  link whose tee marks the waiting job; a clique of three or more is one
  hub. A resource semaphore is a hub per consumed `insert_resource`,
  labelled with its capacity. Locks sit outside the layout, beside their
  members, and take no part in walks.
- ELK routes and Orthogonal edges follow the layout axis.

Chrome, Safari, and Firefox all drive the page, and CI runs it in all three
on pushes to main and on pull requests. If a browser refuses the menu or
the collapse extension, the status line says so and every other control
keeps working.

### Prove two catalogs equivalent

```sh
dsl41 equiv new.jil --against old.jil                       # all tiers
dsl41 equiv new.jil -b old.jil --tier c --scripts 50        # more oracle runs
dsl41 equiv new.jil -b old.jil --rename OLD=NEW --case-fold # renamed estate
```

Tier a is structural (canonical-form diff). Tier b enumerates per-job truth
tables; if a state space is too large, tier b defers and never fails. Tier c
compares oracle traces over seeded deterministic event scripts. Identical
canonical hashes short-circuit to equivalent. Any divergence exits 1.
Typical use: refactor a catalog, by hand or by decompile-edit-rebuild, then
prove that nothing changed.

### JIL -> DSL (decompile)

```sh
dsl41 decompile jobs.jil -o catalog.py
```

The command emits a Python module whose `estate()` returns a
`CatalogBuilder`. By default it checks that the rebuilt catalog matches
the input's canonical form. Recognized structural
patterns fold into builder calls from a closed registry, which `dsl41 folds`
lists. `--no-fold CODE` disables the named fold. Repeat it or pass
comma-separated codes. Follow the [migration procedure](docs/authoring.md#5-bring-an-existing-autosys-estate-in)
to preserve placeholders that can stay unbound or convert a bound variant.

```sh
dsl41 decompile calendars.jil eod.jil -o estate/
```

An `-o` that ends in `/` or names a directory gets a package with one module
per input file and an `__init__.py` whose `estate()` composes them in the order
given. Use the manifest's `files` order when there is one. Each module
builds its own file's jobs. A condition on another file's job stays an
explicit string. A package uses each input's basename for its rebuilt JIL.

### DSL -> JIL (build)

Follow the [Python walkthrough](docs/authoring.md#1-write-jil-or-use-the-python-dsl)
to write a module and build its JIL. In Python, `to_jil()` returns JIL text
and `build()` returns the in-process catalog.

For rollout, the [main config](docs/authoring.md#6-hand-over-for-rollout)
can select JIL and trusted Python modules together. Preparation renders the
Python inputs to JIL and binds the configured properties before compiling.

### De-identify an estate (minify)

```sh
dsl41 minify jobs.jil globals.jil -o minified/     # one file per input
dsl41 minify jobs.jil --mapping names.json         # write the name mapping
```

The mapping file re-identifies the estate. Never commit or share it.

`minify` emits a copy of an estate that still exercises the compiler but no
longer names the estate. The job graph, conditions and their lookbacks,
schedules, exit-code policy, resource gates, and numeric timing hints
survive. Names are renamed into synthetic namespaces, `command` becomes an
inert constant, and comments and observability attributes are dropped.
Every kept value is checked against the closed space its key claims. An
attribute the tool cannot classify stops the run (exit 3) rather than
guessing. A structural verify proves the result isomorphic to the original
under the name mapping. The leak guard is a backstop, not a total check: it
sees tokens of four or more characters that carry a letter. Read the output
before you hand it over.

### Run an estate

For the terminal TUI, positive exported `COLUMNS` and `LINES` values override
its measured size ([Python's size rules](https://docs.python.org/3.12/library/shutil.html#shutil.get_terminal_size)).
Unset both with `unset COLUMNS LINES` before starting the TUI to use automatic sizing.

```sh
dsl41 run jobs.jil --run-root ./run1            # headless engine + control socket
dsl41 run jobs.jil --run-root ./run1 --resume   # after a stop or a crash: replay, reconcile, go on
dsl41 sendevent STARTJOB -J job_a -S ./run1/control.sock
dsl41 query status -S ./run1/control.sock       # focused status groups, local timestamps
dsl41 query status --json -S ./run1/control.sock  # complete UTC JSON for scripts
dsl41 query status --brief -S ./run1/control.sock   # neutral table, including REV
dsl41 query global -N GATE -S ./run1/control.sock   # a global's value and rev
dsl41 ui -S ./run1/control.sock                 # attach the TUI; q detaches
dsl41 run jobs.jil --run-root ./run1 --ui       # ...or one terminal owning both; q stops it
dsl41 rehearse jobs.jil --format summary        # virtual clock: a day in seconds
dsl41 rehearse jobs.jil --check-cadence         # run counts vs cadence bounds; exit 3 on deviation
dsl41 rehearse jobs.jil --check-cadence --sweep fail  # + per-producer failure replays
dsl41 rehearse jobs.jil --check-cadence --sweep flags # + per-flag replays of global-gated jobs
dsl41 off-hold-all -S ./run1/control.sock       # OFF_HOLD every job on operator hold
dsl41 serve -S ./run1/control.sock              # the same TUI over the web
```

`run` executes the estate on the wall clock with real processes, a
durable store (DL-428), the calendar scheduler, and a control socket. Stop it
with SIGINT or SIGTERM. `rehearse` drives the same engine under a virtual
clock with scripted adapters, so a day of the estate plays in seconds.
`sendevent` and `query` are clients of the control socket; every mutation
carries a precondition, and a `sendevent` is answered with its decision.
Every command that takes `--socket` uses `DSL41_SOCKET` when the option
is omitted. An explicit `--socket` wins; one of the two is required.

The TUI is the optional `[ui]` extra. It is a thin client of the control
socket: a jobs table with pending timers and alarms, an explain pane that
says why the selected job has not started, a log tail, and a sendevent
console. In the explain pane (`e`), Enter goes to the job a line names and
Backspace goes back (DL-535).
A banner under the header shows what waits, one state at a time: an update
stopping its jobs, a staged read and its counts (with whether the files changed
again since), or files on disk that no read took. While a read is staged, the
column after the job marks the jobs it touches: `!` it would stop the job, `~` it
changes it, `-` it removes it, as of the read (DL-570).
`u` opens the update pane (DL-571). It reads the files, as `dsl41 reread` does,
unless a read is staged and the files have not changed since; then it previews
that read against the engine's state now. The pane shows the read, the jobs
applying it would stop now with the action for each, a forecast refusal, the
added, changed and removed jobs, and the findings. `a` applies the read the pane
shows, as `dsl41 update NAME` does, after a confirmation that only `y` answers;
`r` reads the files again. `a` is offered only for a staged read with no
forecast refusal while no update stops its jobs and the latest status still
names that read; otherwise the pane says why. The console says in one line what
was applied and stopped, or the refusal. When the connection drops after the
request was sent, the line names the request id; in the terminal it also names
the command that asks for the outcome, and in the served UI the banner and the
revision show it. A confirmation takes only keys made after it opened in the
UI's process, so keys typed before `a` was handled do not answer it. A `y` typed
after `a` still does, even before the dialog reaches a slow screen.
Zooming the
log tail (`m`) turns it into a less-style pager with `/` search, `&` filter,
`n`/`N`, and `F` follow; the operator verbs are unreachable while paging.
The console reads the engine's stored history (`transitions`): the last 500
entries when the viewer joins, then each new entry. It holds 10 000 lines, and
`E` opens the earlier stored entries in the pager, a page per press, back to the
oldest entry the engine keeps (DL-541).
It says in one line when the engine restarted, when entries were pruned before
it read them, when seqs have no stored entries, and when the engine keeps no
history it can read. The alarms column, and the problems view of `v`, count a
job's alarms dated within 24 hours of the engine's present time. An alarm is
dated by its deadline: after a stall or outage longer than that, an alarm raised
late for an old deadline is in the console and not in the problems view, and it
can keep a viewer that joins then from seeing a different, recent alarm. The jobs
title says when the alarm count is unavailable, or incomplete because a read met
seqs with no stored entries or a scan reached its bound of 2000 rows or 8
requests. On a root upgraded in place that mark can stay until an alarm of each
kind older than two days is stored above the earlier build's seqs, or retention
drops them; an attached view then keeps it until its next scan.
`t` opens a read-only triggers view of every pending timer, calendar tick,
and live filewatch with countdowns. The jobs table marks an armed latch as
flag `A`. Verb keys act only while the jobs table has focus. Kill and force
ask first, naming the box members and the revision they act on. F1 opens
the help panel. On the console line F1 opens a screen of every verb and
status instead. Tab or Right takes the grey completion, which never
offers KILLJOB or FORCE_STARTJOB, and Tab never leaves the line (DL-516). Drag
the border between two panes to resize them; `+` and `-` resize the
focused pane (DL-520).

**Copy log text or events**

The clipboard can expose log data and command values to other applications.
Check the selection before sending it.

1. From the jobs table, press `m` for the log or `E` for earlier stored events.
   In the normal layout, Tab twice reaches the log and three times reaches
   event output. The `:` command line is separate.
2. Press `c` or click **Copy** in the footer. Check the source and limits
   above the frozen text. The live view keeps updating.
3. Drag across the text or hold Shift and use the arrows.
   F6 selects the current line. Ctrl+A or F7 selects all.
4. Press Ctrl+C or Enter. The byte count tells you how much the UI requested.
   Check the paste in the receiving application.
5. Press Esc to return to the same pane. Inside the frozen view, `q` also
   returns. At the live console, `q` quits.

The view includes offscreen retained lines that pass the pager filter.
The tail starts within the last 8,192 bytes and splits each read into lines.
The first line can be partial. The pager holds 10,000 lines.
The console holds 10,000 rendered rows. Copy starts after the last
incomplete or unavailable entry. A gap can mean the console dropped part
of a wrapped entry, the text exceeded 6 MiB or plain text was unavailable.

Soft wraps add no line breaks. Tabs stay intact, but different tab widths
can shift the starting column. Copy removes terminal control characters.
Printable parts of escape sequences such as `[31m` can remain.

A snapshot holds at most 6 MiB of UTF-8, 10,000 lines and 65,536 tabs.
Use `&` to filter the pager. For large console output, try native selection
below. Select at most 32 KiB per clipboard request.

A terminal, tmux or browser can block OSC 52 clipboard requests.
In a browser, check the site's clipboard write permission and try again.
If the paste still fails, native selection copies visible cells and may
change spacing. The keys depend on your terminal and settings.

- Try [Option+drag in iTerm2 or Shift+drag in GNOME Terminal or Windows Terminal](https://textual.textualize.io/FAQ/).
  Use the terminal's **Copy** command.
- In macOS Terminal, temporarily turn off
  [View > Allow Mouse Reporting](https://support.apple.com/guide/terminal/turn-on-mouse-reporting-trmlc69728a5/mac).
  Drag to select, press Command+C and restore the previous setting.

See [client checks and limits](docs/cli-tui-qualification.md#copy-delivery)
for what the tests cover (DL-604).

An operator hold is `on_hold`: `sendevent ON_HOLD` sets it, and
`sendevent OFF_HOLD` or `off-hold-all` releases it. Taking an idle manual job
or box off hold leaves it ready for a later STARTJOB.
[Operator hold guidance](docs/operations.md#release-a-go-live-that-loads-every-job-on-hold).

The scheduler obeys `run_calendar` and `exclude_calendar`. Standard
calendar day sets apply on the job's local day, run minus exclude. A
built-in autocal rule engine interprets extended calendars. An exhausted
calendar makes the job dormant; it is not an error. Before the engine
starts, preflight examines the calendar wiring: dangling references are
errors, and empty or stale calendars are warnings.

`timezone:` names resolve the vendor's way: the zone database first,
case-insensitive, then the instance's ujo_timezones table. Capture that
table read-only with `autotimezone -l` and pass the listing with
`--timezone-map`. Without a map, a city name such as `Zurich` falls back to
the unique zone whose city component matches (`Europe/Zurich`), with a
preflight warning. POSIX fixed offsets (`GMT+5`, west-positive) work. An
unresolvable name is a preflight error that names the remedy.

Where dsl41's default reading of an estate can differ from AutoSys,
`--semantics NAME=VALUE` selects the other reading and records it with the
run; the switches are listed in "Semantic switches",
[docs/runner-design.md](docs/runner-design.md) §8a.

### Serve the TUI over the web

`dsl41 serve -S ./run1/control.sock` wraps
[textual-serve](https://github.com/Textualize/textual-serve) around the
same app. Every browser tab gets its own `dsl41 ui --socket` subprocess
attached to the run, shown as a terminal. textual-serve ships no
authentication, so the default bind is loopback (`127.0.0.1:8000`). To reach
it from another host, use a reverse proxy or an SSH tunnel, never a wider
`--host`:

```sh
# tunnel: from the operator's machine
ssh -L 8000:localhost:8000 runhost

# or an nginx location block on the run host
location /dsl41/ {
    proxy_pass http://127.0.0.1:8000/;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
}
```

Put authentication (basic auth, an OIDC gate, client certificates) in that
proxy layer. dsl41 has none of its own here. The control socket is mode
0600 from birth (0660 when an access map names a socket group), so `serve`
only reaches what its own user can already reach directly. It does not
widen access; it makes existing access reachable from a browser.

For a person's own roles and audit name, the site imports
`runner_web.serve_people(resolve, socket_path=..., public_url=..., control_socket=...)`
(DL-499, DL-507). Its backend runs under the engine's account on a Unix socket.
The proxy authenticates the browser and sets the headers the site's lookup reads.
`public_url` may carry a base path that the proxy strips.
`extra_origins` lists further origins (`scheme://host[:port]`) for the same UI; each
page links to and admits only the origin its request came under (DL-509).
The lookup reads the request's headers and supplies each tab's user id and roles.
Its UI wraps every request so the engine decides and records it as `app/<user>`.
A denied status read ends the detached viewer with exit 2.
See [the deployment recipe and limits](docs/deploy.md#serve-people-behind-the-authenticating-proxy)
and [the access contract](docs/access-model.md#9-the-web-tier).
`dsl41 serve` continues to act as its own OS account.

### Run history

```sh
dsl41 runs ./run1                            # one row per job run, this root
dsl41 runs ./run1 ./run2 --job extract       # multiple roots, one job
dsl41 runs ./run1 --format json
```

`runs` folds run history from a run root's store, configuration row, and spool (DL-428).
It is offline only: no control socket, no live engine. `--format`
is `table` (default), `json`, or `csv`. Every row carries its
`catalog_hash`, so a caller can segment a series by watching that field
change. A run root with no stored inputs reports its rows as
`fidelity=records_only`, with a warning on stderr. A run whose opening rev
the read cannot find keeps its row, marked `definition_unknown`, with one
warning line on stderr; the other rows print as usual. Such a row has a null
`catalog_hash` and no verdict from a bare exit code. A null hash is not a
change: skip the row when segmenting.

### Training estate (examples/nightbank)

A synthetic bank overnight estate: three regions closing follow-the-sun,
demand-driven refdata, and a human approval before the start-of-day flip.
Scripted incidents (stalled feeds, hung jobs, failed loads) need an
operator's response. Start with
[examples/nightbank/README.md](examples/nightbank/README.md). The example is
repo-only; it is not packaged.

The service drill runs the engine unit in a podman container on Ubuntu 24.04 and
Rocky 8: `examples/nightbank/deploy/drill-local.sh --image ubuntu|el8 all`
([DRILL.md](examples/nightbank/deploy/DRILL.md)).
For local Podman layer reuse and per-session image isolation, follow the
[workflow lane instructions](examples/workflows/README.md#integration-lane).
Run the seven DST scenarios with `bash scripts/dst-drill-local.sh`
([DST drill](examples/dst-drill/README.md#run-it)).

[tests/test_nightbank_example.py](tests/test_nightbank_example.py) checks seeded
interleavings of engine restart, a spawn decided and never acted on, and
duplicated and stale completions. The harness permits an interrupted run to
execute in a later engine incarnation (DL-424); it rejects duplicate execution
within one incarnation and repetition after an uninterrupted execution.
`concurrency-model.md` §9 resolves to [the decision log](docs/decision-log.md).

### Recoverable file processing (examples/file_processing)

A building block for estates that process delivered files: an archiver and
a processor as two ordinary CMD jobs behind an existing file watcher, a
SQLite ledger, immutable content-addressed objects, a JSON handover per
work item, and an operator interface that lists, shows and rules stuck
work. The owner's rulings are in
[examples/file_processing/CONTRACT.md](examples/file_processing/CONTRACT.md)
and the design in
[examples/file_processing/README.md](examples/file_processing/README.md)
(DL-404). The library is `dsl41.file_processing`. A job author adds the two
jobs with `add_file_processing_jobs` and deploys
`python -m dsl41.file_processing_worker` with their own handler
([authoring §1.1](docs/authoring.md#11-add-file-processing-to-an-estate)).
The handler and operator CLIs under `examples/` are samples. The README's
exercise runs the example estate under the real engine on one host, through
a stop and an operator's rejection (DL-424).

## Implementation memo

The compiler modules build in this order: ast_jil, conditions, ir, lint,
derive, viz, oracle, equiv, backend_uc, dsl (DL-03); backend_uc is retired in
2.0.0. The DSL is last by design. The runner sits on the oracle. There is no re-export facade: every
consumer imports a name from the module that owns it.

### Source map

Front end and IR:

- `src/dsl41/ast_jil.py`: the JIL statement scanner, the AST, and the
  preserve and canonical renderers. Fidelity contract F1-F4: preserve mode
  is byte-exact (`render(parse(x)) == x`), canonical mode is a fixpoint.
- `grammars/condition.lark`: the condition-expression grammar (lark, LALR).
  One flat rule; `&` and `|` have equal precedence and associate left.
- `src/dsl41/conditions.py`: the lark loader and the Tree-to-Cond
  transformer for `condition`, `box_success`, and `box_failure`
  expressions, with lookbacks and span retention.
- `src/dsl41/ir.py`: the IR-F Pydantic entity models and AST-to-IR-F
  lowering. Unknown attributes are refused unless `permit_unknown` is set.
  Calendar and cycle repeat-key lanes keep real autocal exports loadable.
- `src/dsl41/lint.py`: the Violation model and rules L001-L025.
- `src/dsl41/derive.py`: IR-F to IR-G. Seven analysis passes produce the
  edges, mutex pairs, box tree, same-cycle detection, and the M01-M36
  mapping-row classification.
- `src/dsl41/nav.py`: pure job navigation over IR-G: dependency neighbors,
  transitive reachability, paths and box membership.
- `src/dsl41/cli_nav.py`: the `nav` command, JSON and text output, and
  navigation from a decompiled module's in-memory estate.

Visualization:

- `src/dsl41/viz.py`: the Markdown report of per-workflow Mermaid charts:
  component split, trigger and lock grammar, E/A/R arrows, collapse
  threshold, and the appendices.
- `src/dsl41/viz_html.py`: the same report as one self-contained page
  (`html`), and the whole-graph chart alone (`html-chart`). mermaid and ELK
  are vendored under `src/dsl41/_vendor/`.
- `src/dsl41/viz_explore.py`: the cytoscape.js elements and the page for
  `explore`: the compound-node box tree, external-node synthesis, edge
  annotations, condition shapes, lock hubs, ELK layout, and navigation.

Semantics:

- `src/dsl41/oracle_state.py`: the oracle's state and event vocabulary:
  JobStatus, Event, TraceEntry, the frozen runtime rows, RuntimeState with
  its typed verbs, the timer heap, and the input transaction. It imports
  nothing from the interpreter.
- `src/dsl41/job_chart.py`: the composite `job` statechart: one job's status,
  flags and holding in one declaration, the one source of a job's moves;
  the oracle drives it for STATUS, the starts, KILLJOB, the TIMER input,
  the flags, RELEASE_RESOURCE, the readmission, the box rules, a box's
  ON_NOEXEC on the jobs it contains and the cascade's moments. It holds the
  contract, the guards and the actions; its two other parts are
  `src/dsl41/job_chart_events.py` (the events, the data and the payloads) and
  `src/dsl41/job_chart_rows.py` (the states, the rows and a row's
  configuration), and each name is imported from the module that defines it.
- `src/dsl41/scan_chart.py`: the `queue_scan` statechart, the queue scan's
  one coordinator per oracle: its passes, each waiter's turn behind its
  readmission's cascade, a scan asked inside a pass, and the upgrade of an
  admit-only scan to a full one.
- `src/dsl41/oracle.py`: the AutoSys discrete-event interpreter, `Oracle`:
  script-driven completion, edge-triggered re-evaluation, and `InputBatch`,
  one admitted input as one store transaction. Every job row moves through
  the `job` chart: each input a root item, its cascade on the executor's
  worklist, and a hook that writes each microstep's moves and stops a
  cascade that does not end at an item cap. The engine, every replay,
  preflight and equiv build it; it reproduces the golden digests. It is
  built in layers, one module each:
  - `src/dsl41/oracle_reads.py`: the store, the trace and the reads:
    condition truth, box membership, admission, an ignored flag input.
  - `src/dsl41/oracle_schedule.py`: the clock's reads and the timers:
    run_window, deferrals, the queued recheck's calendars, the deadlines.
  - `src/dsl41/oracle_cascade.py`: the cascade: what each row sends beyond
    its own move, the moments that iterate, and the gates that choose each
    rule's audience. A box's end FAILURE or TERMINATED kills its live
    job_terminator members only while the run that ended is still the
    box's run.
  - `src/dsl41/oracle_writers.py`: the hook's write for each row the chart
    can fire, and the error for a fired row it has no write for.
- `src/dsl41/oracle_facts.py`: the payloads the oracle gives the `job`
  chart, each oracle fact computed on its first read, and a job instance's
  data.
- `src/dsl41/oracle_explain.py`: why a job has not started, for `explain`:
  what wakes it, what the chart would do with one named attempt now and
  which gate decides, and the pool's shortages, holders and blockers. It
  reads the oracle and writes nothing.
- `src/dsl41/start_refusals.py`: pure trace counts by job, run and refused-status class,
  shared by the terminal UI and rehearsal reports.
- `src/dsl41/oracle_intents.py`: the cascade's payloads, the moments'
  steps, the queue scan's record, and the intents a row's action reports
  for the hook.
- `src/dsl41/capacity.py`: sized buckets (machine `max_load`, resource
  amounts) and the QUE_WAIT queue with its admission order.
- `src/dsl41/semantics.py`: the closed registry of semantic switches
  (`--semantics NAME=VALUE`). Each default lives in code, and each switch
  names the jobs and calendars it can change (DL-252).
- `src/dsl41/autocal.py`: the extended-calendar rule interpreter: pure
  functions from CalendarIR and CycleIR to day sets, per SEM-36..39.
  Undocumented composition corners run on pinned defaults, so an ordinary
  estate always schedules.
- `src/dsl41/timezones.py`: SEM-35 name resolution (zoneinfo, the
  `--timezone-map` table, the unique-city default, POSIX offsets) and the
  one scheduling conversion from naive UTC to local time. It imports nothing
  from dsl41.
- `src/dsl41/equiv.py`: the canonical form and the three equivalence tiers.

Backend and DSL:

- `src/dsl41/dsl.py`: the builder surface (`job`, `box`, `sequence`,
  `parallel`) and the decompiler, extracted from corpus-observed patterns
  only.
- `src/dsl41/file_processing.py`: the recoverable file-processing workers,
  `archive` and `process`, the handler and reconciler protocols, and the
  operator interface (`list_work`, `show_work`, `rule_work`) over one
  privately managed root: inbox, immutable objects, TODO handover, SQLite
  ledger with an append-only decision record, one lock per role (DL-404).
- `src/dsl41/file_processing_charts.py`: the flat `file_archive` and
  `file_process` charts run by the executor; every ledger state write is
  the executor's leaf. Not runner machine registrations.
- `src/dsl41/file_processing_dsl.py`: `add_file_processing_jobs`, the two
  CMD jobs (archiver on the watcher, processor on the archiver with zero
  lookback) added to an existing Python estate.
- `src/dsl41/file_processing_worker.py`: the deployed worker command,
  `python -m dsl41.file_processing_worker archive|process`, which loads the
  job author's handler from `--handler MODULE:FACTORY` and maps outcomes to
  the contract's exit codes.

Tools:

- `src/dsl41/placeholders.py`: `~{$NAME}~` resolution from properties
  files, behind `resolve`. Nothing in the core imports it.
- `src/dsl41/minify.py` and `src/dsl41/minify_rules.py`: the minifier and
  its KEEP/RENAME/REPLACE/DROP table with one value predicate per key. A
  key in no class stops the run.
- `src/dsl41/simulation_register.py` and
  `src/dsl41/simulation_register_rows.py`: the coverage register behind
  [docs/simulation-coverage.md](docs/simulation-coverage.md):
  the row model and the rows as data. A test derives every surface's
  members from the code and fails on a member with no row.
- `src/dsl41/rehearse_check.py`: `rehearse --check-cadence`.

Runner:

- `src/dsl41/status_hook.py`: the bounded site notification worker and failure-unit helper (DL-446).
- `src/dsl41/runner.py`: the engine: the single-writer loop over the
  oracle, with the dispatch table, the time-ordered event queue, the
  stale-completion gate, admission, and dispatch behind a `dispatch`
  record.
- `src/dsl41/runner_startup.py`: taking possession of a run root: genesis
  and resume (acquire, replay, end what carries the run root's cookie,
  reconcile the spool, dispatch the starts the previous engine decided and
  never launched).
- `src/dsl41/runner_cutover.py`: the conversion of a cleanly stopped
  state-29 store to state 30 at the engine's start, from its last snapshot
  (DL-601).
- `src/dsl41/runner_clock.py`: the Clock protocol, VirtualClock, RealClock,
  and EngineError.
- `src/dsl41/runner_codes.py`: the stable codes of the control protocol's
  `ok: false` answers, and the typed rejection a gate returns. It imports
  nothing from dsl41.
- `src/dsl41/runner_adapters.py`: the adapter contracts and every adapter:
  FakeAdapter, LocalCommandAdapter (each command under the wrapper, observed
  by the attempt tier), FileWatcherAdapter and the spool readers.
- `src/dsl41/runner_admission.py`: the one order every input takes (dedup,
  stamp, append, apply, decide, record), the Attempt and ApplyResult
  records, the decision index that answers a retry, the envelope with
  its mandatory preconditions, and the dispatch plan a decision implies.
- `src/dsl41/runner_access.py`: the access perimeter
  ([docs/access-model.md](docs/access-model.md)):
  the optional `--access-map`, its gates over the control verbs, denial
  receipts, and the privileged ledger. With no map, nothing changes.
- `src/dsl41/runner_history.py`: run history for `runs`, a projection over
  the store's records, its configuration row, and the spool.
- `src/dsl41/runner_journal.py`: the engine's record over its store: the
  record kinds, the one writer (an admission is one transaction), the
  projection onto the subscribe wire, the open table of attempts, pending
  starts and follow-up plans, the snapshot, `read_journal`, `replay_inputs`
  and `read_backfill`.
- `src/dsl41/runner_store.py`: the engine's only durable record: one SQLite
  file per run root, `engine.db`, holding append-only
  canonical records, an append-only configuration history, snapshots and
  pruning, under one writer with synchronous commits, and the transition
  rows each record produced with their coverage; `MemoryStore` is its
  in-memory twin for rehearsal and tests.
- `src/dsl41/runner_archive.py`: the archive database, `archive.db`, and its
  worker thread: verified copies of the rows retention prunes, kept for
  `archive_days` with the lines of history they were on, and read with SQL
  through views of the current line (DL-545).
- `src/dsl41/runner_retention.py`: the run root's file retention: the runs,
  logs and plans older, by a day, than the store's first row, listed by a
  worker thread and removed, or moved to `expired_dir`, in the loop's owed
  steps (DL-557).
- `src/dsl41/runner_transitions.py`: the committed transition rows: the
  start's settling of the rows with the retained journal, and the
  `transitions` query's request and answer (DL-536).
- `src/dsl41/runner_runs.py`: the `history` query: a job's past runs, one page
  folded from the history index (DL-540).
- `src/dsl41/runner_config.py`: what an engine runs under:
  `RuntimeProfile` and `runtime_hash`, the configuration row that holds the
  catalog, the profile and the marked set, and `engine.toml`'s stop grace,
  snapshot cadence, retention and archive.
- `src/dsl41/idempotence.py`: the idempotence declaration:
  `non-idempotent.toml` beside the main config names the jobs whose interrupted
  attempt waits for the operator, with its canonical bytes for the reload
  token, and the four `DSL41_*` variables each `dispatch` record carries.
- `src/dsl41/runner_environment.py`: literal job environments and stream
  paths resolved before profile execution (DL-447).
- `src/dsl41/runner_ledger.py`: one engine per run root: the flock held
  for the process lifetime, its holder note, and the state-machine
  version a store and its snapshots carry.
- `src/dsl41/job_timer.py`: a job's recurrence from detached trigger inputs (DL-590).
- `src/dsl41/job_schedule.py`: a job's settled schedule boundary, pending occurrence and accounting.
- `src/dsl41/runner_scheduler.py`: immutable schedule settings for legacy Python callers.
- `src/dsl41/runtime_policy.py`: revisioned execution settings, parsing and policy refusals.
- `src/dsl41/runner_preflight.py`: the ERROR/WARN item model and its
  rules: job type, machine resolution, owner, calendars, timezones,
  resources, oracle construction, and the AND-success skeleton cycle that
  disables `plan`.
- `src/dsl41/reload_diff.py`: the redeploy diff as pure functions over two
  catalogs: a job's definition hash without source spans, the added,
  removed, changed and unchanged sets with the reason for an indirect
  change, structural-box analysis, and internal plan identity.
- `src/dsl41/reload_plan.py`: `reread` as a module: it loads the estate from disk, lints it under its policy, diffs it against
  the live catalog the engine supplies, and stores
  the candidate files and `plan.json` under `plans/<token>/`, the plan file
  last. Its `tree_active` gives the names of the update's box-membership refusal,
  for the admission and the forecast alike (DL-559).
- `src/dsl41/reload_update.py`: the 2.x update machine: the
  declared `UPDATE` statechart (IDLE, STOPPING, APPLIED, REFUSED), the
  admission that re-checks the revision and the stop set (a box-membership change
  is refused while a touched tree is active, DL-559),
  the tier that records the intent in the store, stops each job and applies,
  and the application's per-job carry onto the oracle's state.
- `src/dsl41/runner_update.py`: the engine's side of the update: the
  request as one step of the single writer, the candidate loaded from the
  plan's own bytes, the stops through the attempt tier, the dispatch filter,
  the outcomes kept back until the application, and the `config intent` and
  `config applied` records with the new configuration row.
- `src/dsl41/runner_control.py`: the control plane, both ends: the
  unix-socket server (sendevent parity, queries, subscribe), the wire
  vocabulary, and three clients (persistent async for the TUI, one-shot
  blocking for the CLI, a blocking generator for `subscribe`). The
  protocol is
  [docs/control-protocol.md](docs/control-protocol.md).
- `src/dsl41/runner_wrapper.py`: the per-run wrapper, stdlib-only. It
  records `spawn.json` and `status.json` durably, and on lifeline EOF it
  kills and records.
- `src/dsl41/runner_procid.py`: the durable-write sequence (fsync, rename,
  fsync) and process identity (boot id, pid plus start time, group kill, the
  `/proc` scan for the cookie) shared by the wrapper and the engine. The supervisor tier is retired (DL-424).
- `src/dsl41/runner_web.py`: `serve_people`, the person-aware Unix-socket
  service behind a site proxy, with one lookup and UI child per tab (DL-499).
- `src/dsl41/runner_tui.py`: the Textual TUI, a thin client of the control
  socket. Every view comes from the idempotent queries; subscribe is only
  a wake-up signal.
- `src/dsl41/tui_copy.py` prepares frozen output, retains complete console
  writes and bounds clipboard requests (DL-604).
- `src/dsl41/job_filter.py`: the TUI's jobs filter line read into a
  predicate or a one-line refusal (DL-511).
- `src/dsl41/match_bound.py`: runs the matching of a person's pattern
  under a limit of the process's processor time (DL-514).
- `src/dsl41/console_words.py`: the TUI event console's verbs and statuses,
  each with one line of meaning, and the completion of a half-typed line (DL-516).
- `src/dsl41/pane_layout.py`: the sizes of the TUI's three splits and their
  limits (DL-520).

Shared cores:

- `src/dsl41/display_time.py`: host-local timestamps for CLI and TUI display (DL-473).
- `src/dsl41/canon.py`: the canonical serialization behind every digest.
- `src/dsl41/state_machine.py`: the statechart executor of
  `docs/statechart-engine.md`: `Statechart` declarations, the `Executor`,
  its errors under `StatechartError`, `well_formed`, and the hit recording
  the test suite turns on. Standard library only. The supervisor use is
  retired (DL-424).
- `src/dsl41/machines.py`: the registry of declared state machines.
- `src/dsl41/engine_charts.py`: the 2.x engine lifecycle and attempt
  statecharts: STARTING, RUNNING, DRAINING, STOPPED for the engine;
  SPAWNING, RUNNING, STOPPING, ENDED for one attempt, with the outcome
  derived from the wrapper's exit record.
- `src/dsl41/runner_attempts.py`: the 2.x attempt and engine lifecycle tiers:
  the exit record from `status.json`, the oracle mapping, the interruption
  rule's plans, and the tiers that post the two charts' events and carry out
  their intents through injected protocols.
- `src/dsl41/runner_stops.py`: the engine's side of those tiers: a stop asked
  of the wrapper (a `kill` line or the closed pipe), the lost wrapper's
  marker look, the start-up function that ends what carries the run root's
  marker, the drain's deadline, and the hand-back of each outcome and
  lifecycle intent to the engine.
- `src/dsl41/time_watchdog.py`: the timing helper the engine wraps its synchronous reads of
  paths and services it does not own in: one stderr line when a block took over 3 s (DL-572).
  Also the loop's stall timer that `dsl41 run` starts (DL-574). It imports nothing from dsl41.
- `src/dsl41/main_config.py`: the host config, include globs, captured compiler inputs,
  lint policy and original source mapping (DL-437).
- `src/dsl41/estate_manifest.py`: the estate manifest, `estate.toml`: the
  application's one declaration of its catalog files, properties layers,
  timezone and semantic switches, read by the verbs' `--manifest` option.

CLI and scripts:

- `src/dsl41/cli.py` builds the typer app and registers every verb in help
  order. The verbs live one module per domain: `cli_common.py` (shared
  options, the catalog loader, and the readings that turn an exception or a
  control answer into an exit code), `cli_compile.py`, `cli_run.py`,
  and `cli_control.py`.
- `src/dsl41/cli_output.py`: shared prepared status and reload views; focused and neutral text (DL-482).
- `src/dsl41/reread_worker.py`: isolated engine-owned preparation and passive forecast (DL-463).
- `src/dsl41/cli_reload.py`: the 2.x `reread` and `update` verbs: their
  rendering and exit codes, with the engine reached through one function
  bound to the control socket's v5 `reread` and `update` verbs (DL-463, DL-498).
  Both use `-S` or `DSL41_SOCKET`. Reread stages what it read; `update NAME` applies
  that read and `update --reread` reads and applies (DL-569).
  JIL-only launches refuse reload. Status annotates the staged read's forecast.
  `--style focused|neutral` chooses the text layout; focused is the default (DL-482).
- `src/dsl41/__main__.py`: `python -m dsl41`, which `serve` uses to spawn
  one `dsl41 ui` per browser session.
- `src/dsl41/__init__.py`: the module map docstring. No exports.
- `scripts/arch_check.py`: the architecture gate CI runs next to ruff and
  mypy. Blocking checks: a body duplicated across modules, a new private
  cross-module import under `src/`, a citation token with no row in
  [docs/citation-index.md](docs/citation-index.md),
  a `test_...` name in the docs that no test defines, a module file name in
  the docs that git does not know, a `src/dsl41` module the Source map
  above does not name, and an IR-F schema
  change without an `IR_VERSION` bump. Size checks are advisory, ratcheted
  against `scripts/arch_baseline.json`. It also reports when a conceptual
  review is due, and which specifications under `docs/` are due a spec
  review (`--spec-status` prints the table).
- `scripts/render_decision_index.py`: writes `docs/decision-index.md` from
  the decision log and the tracked docs that cite each entry (DL-276).
- `scripts/render_state_machines.py`: writes `docs/state-machines.md`, a
  diagram with regions, choices and deferrals, and the row, branch and state
  tables, per registered statechart.
- `scripts/render_job_lifecycle.py`: writes `docs/job-chart-lifecycle.md`, the job
  chart's lifecycle, flags and holding as one line per transition, with the
  folded rows counted, and `docs/chart-lifecycles.md`, the same view of every
  other registered chart (`--chart NAME` prints one chart's view, `--full` the
  folded rows too).
- `scripts/transition_coverage.py`: the gate that fails when a statechart's
  unmarked row, branch, guard outcome, deferral or release has no recorded
  hit.

### Tests

The suite has 126 test files (`pytest --collect-only -q` shows the current
count) and a 31-file synthetic or doc-derived JIL corpus under
`tests/corpus/`. Every oracle trace test runs three times: against the
oracle directly, through the engine under a virtual clock via
`tests/bisim_harness.py`, and against an oracle that applies each input
to a fork first via `tests/fork_harness.py`. The browser tests need
`DSL41_BROWSER_TESTS=1` and installed playwright browsers
(`uv run playwright install chromium webkit firefox`); a plain `pytest -q`
skips them, and CI's explore-page job runs them.

Compiler:

- `tests/test_ast_fidelity.py`: F1-F4 round-trip fidelity, scanner
  structure and error paths, whitespace edge cases.
- `tests/test_condition_grammar.py`: grammar-level accept and reject
  cases, doc-derived only; precedence is pinned here.
- `tests/test_conditions.py`: Cond model shapes, lookback semantics, span
  retention.
- `tests/test_ir.py`: lowering decisions, subcommand support,
  type-inapplicable attributes.
- `tests/test_lint.py`: the IR-F lint rules and the lint CLI exit-code
  contract.
- `tests/test_derive.py`: the seven IR-G passes and the graph-rule lint
  additions.
- `tests/test_viz.py`: Mermaid render structure, the markdown report
  (components, appendices, mutex encodings), and the viz CLI.
- `tests/test_viz_html.py`: the `html` page (chart parity with the report,
  the JSON-embedding escape invariant, vendored-asset integrity, appendix
  parity) and the `html-chart` page.
- `tests/test_viz_explore.py`: the `explore` page's emission: box parents,
  external-node synthesis, edge classes, condition shapes and branch
  labels checked over the whole corpus, lock hubs and links, the escape
  invariant, vendored-payload integrity, script order, and CLI flag
  absorption.
- `tests/test_viz_explore_browser.py`: the `explore` page running in
  chromium, webkit, and firefox: layout completes, and the toolbar, its
  menus, find, focus, panels, context menu, collapse, condition badge,
  branch paint, and lock controls respond without throwing.
- `tests/test_oracle.py`: the AutoSys oracle trace tests against the SEM
  entries.
- `tests/test_oracle_goldens.py`: the oracle reproduces the golden digests
  recorded before DL-351 over the goldens' sample (`tests/oracle_goldens.py`,
  its inputs and renderings in `tests/oracle_inputs.py`; CI replays the whole
  sample).
- `tests/test_resources.py`: resource-manager tests that need direct
  oracle access, including the cross-order safety and liveness property.
- `tests/test_semantics.py`: the semantic-switch registry, the
  runtime-profile field that records overrides, the path from the command
  line to the stored configuration, and the `ice-lookback` switch across the
  manifest, the engine and replay (DL-252).
- `tests/test_autocal.py`: every worked example the vendor docs contain,
  plus one test per pinned default or refusal.
- `tests/test_autocal_breadth.py`: breadth over the interpreter, the
  scheduler and preflight wiring, and the calendar lanes, with every
  expected date derived by hand from the real calendar.
- `tests/test_timezones.py`: the name-resolution ladder and the naive-UTC
  to local conversion at both DST edges.
- `tests/test_time_watchdog.py`: the helper's line, the exception and decorator forms, and
  one slow read for each place the engine wraps (DL-572); the loop's stall timer (DL-574).
- `tests/test_equiv.py`: the canonical form, tiers a, b, and c, the
  truth-table lint rules, and the equiv CLI.
- `tests/test_dsl.py`: the corpus-extracted builders, condition source
  fidelity, and the decompile round-trip property.
- `tests/test_build_cli.py`: the decompiled module's `estate()` shape, the
  `build` verb's write, print and check modes, and its refusals.
- `tests/test_placeholders.py`: every format decision of the templating
  preprocessor, plus a resolved corpus run through the pipeline.
- `tests/test_minify.py`: the minifier's classes, naming, condition
  rewrite, structural verify, leak guard, and CLI exit codes, with a
  triggering and a non-triggering case per refusal.
- `tests/test_simulation_register.py`: the coverage register's own gate:
  every derived surface's members are computed from the code and must
  match the rows; ids are unique; the checked document matches the rows.
- `tests/test_arch_check.py`: each blocking check of the architecture gate,
  the advisory size ratchet, and the spec-review status, tripped and not
  tripped.
- `tests/test_branch_coverage_script.py`: the branch-only coverage report,
  `scripts/branch_coverage.py`, over synthetic coverage JSON (DL-265).
- `tests/test_docs_hygiene.py`: no merge-conflict marker reaches the
  documentation (DL-237).
- `tests/test_docs_links.py`: repository links in the documentation are
  relative and resolve to GitHub's heading ids, the build's rewrite of
  README.md for PyPI (DL-239), and every glossary entry has a link.
- `tests/test_architecture_doc.py`: every diagram label in the
  architecture overview names a real module, CLI verb, process or actor.
- `tests/test_decision_index.py`: the committed decision index is the
  rendering, and the generator's parsing, title and citation rules
  (DL-276).
- `tests/test_state_machine.py`: the executor's hit recording over a small
  invented chart, the session plugin, the standard-library boundary, and
  that every registered machine is well formed.
- `tests/test_transition_coverage.py`: the transition coverage gate, passing
  and failing, with marks and a missing file.
- `tests/test_state_machines_doc.py`: the committed state-machine doc is the
  rendering, and the generator's diagram and table rules.
- `tests/transition_hits_plugin.py`: the pytest plugin that turns hit
  recording on and writes `.transition-hits.json`.
- `tests/leak_detector_plugin.py`: the pytest plugin that fails a test which
  leaves global process state changed: signal handlers, the environment, a
  child process not yet reaped, a live non-daemon thread, and the rest it
  lists.
- `tests/test_leak_detector.py`: each of the leak detector's probes names a
  leak made on purpose, and the plugin fails a leaking test in a real run.
- `tests/test_statechart.py`: the executor's conformance to
  `docs/statechart-engine.md`, one test per rule, named by section, with a
  mutant check that breaks one rule at a time.
- `tests/test_statechart_tooling.py`: the statechart well-formedness rules,
  coverage hits, the completeness generator against a hand-written table,
  and the structured error report.
- `tests/test_statechart_stop.py`: a `StatechartError` stops every tier
  before any durable write, and the engine exits 7.
- `tests/statechart_completeness.py`: the generated completeness test that a
  converted machine's test module calls (§13).
- `tests/test_examples.py`: the three workflow examples' catalogs lower
  cleanly with their placeholders resolved (DL-237).

Runner:

- `tests/test_runner.py`: the engine loop: timers, VirtualClock, dispatch,
  cancellation, the horizon discipline, the stale-completion gate, and the
  oracle-versus-engine properties.
- `tests/test_runner_lifecycle.py`: the wrapper process matrix, the
  phase-boundary kill matrix, spoofed-record and boot-flip guards, and the
  engine-SIGKILL crash-recovery test (`tests/runner_crash_driver.py` is its
  engine subprocess).
- `tests/test_runner_journal.py`: the store's record shapes, the wire
  projection, the open table, the snapshot, catalog-hash sensitivity,
  replay fidelity, and the `journal` CLI.
- `tests/test_run_history.py`: the `runs` CLI: per-root and multi-root
  folding, the filters, a history spanning a boundary, and the
  `records_only` fidelity degrade.
- `tests/test_ledger.py`: one engine per run root, the eligibility gate, a
  SIGKILLed holder, the fence, and the start a crash left undispatched.
- `tests/test_runner_leadership.py`: one engine per run root under real
  processes: the flock refused across processes and released by the
  kernel, the inode fence, and the dispatch window.
- `tests/test_admission.py`: the frozen admission order, the frontier
  invariants, the decision index, and two-pass replay.
- `tests/test_preconditions.py`: mandatory preconditions and the versioned
  wire: the refusals, the check, refused versus rejected in the log, retry
  ordering, and the operator's exit codes and `request_id`.
- `tests/test_decision_record.py`: the one-line `decision` record and the
  `dispatch` record after it, a crash at every append, the version
  handshake, and what the subscribe stream promises.
- `tests/test_recovery.py`: recovering a mutation whose answer was lost:
  every failure after the write is `delivered`, a torn line at EOF is never
  parsed, and re-running with the printed replay flags is an exact retry.
- `tests/test_dispatch.py`: the dispatch plan: the ghost-run gate,
  supersession by exact desired state, one kill per run, and at-most-once
  launch.
- `tests/test_resume_dispatch.py`: resume's decision for a live start that
  left no run directory: a dispatched one fails or relaunches its watch, a
  decided one is dispatched, and anything else is left.
- `tests/test_access.py`: the access perimeter's obligations in order,
  from zero-config unchanged to actor overwrite.
- `tests/test_runner_adapters.py`: RealClock, LocalCommandAdapter end to
  end, FileWatcherAdapter polling under VirtualClock, and the result
  mapping.
- `tests/test_runner_scheduler.py`: occurrence math, timezone and DST
  corners, engine integration under the virtual clock, resume
  re-anchoring, missed-tick drops, the preflight rule fixtures, and the
  calendar rules.
- `tests/test_runner_control.py`: the control socket verbs and queries,
  subscribe backfill and the live seam, socket hygiene, and the run,
  rehearse, sendevent, and query CLIs.
- `tests/test_subscriber_bound.py`: on real sockets, a stalled subscriber
  removed at the backlog budget, a healthy one kept, a reconnect from its
  cursor that gets the rest exactly once, and a shutdown that a stalled
  peer cannot hang (DL-267).
- `tests/test_rehearse_check.py`: `rehearse --check-cadence` and its CLI
  wiring over inline estates.
- `tests/test_runner_tui.py`: the TUI (skipped without the `[ui]` extra):
  the console parser, ControlClient against a real server, the pilot
  smokes, the log pager, and the safety suite (table-scoped verb keys,
  confirmations, quit posture, help panel).
- `tests/test_job_filter.py`: the jobs filter's word forms, negations and
  refusals, and a property that the reader and its predicate never raise
  (DL-511).
- `tests/test_match_bound.py`: the processor-time limit on a person's
  pattern: backtracking shapes stopped, the handler kept, nested and
  unbounded passes (DL-514).
- `tests/test_console_words.py`: the event console's status table and the
  completion of each word, with a property that a completion extends the line as
  typed (DL-516).
- `tests/test_pane_layout.py`: the sizes of the TUI's splits: limits, ratios
  kept across a change of size, and a screen too small for the limits (DL-520).
- `tests/test_control_as.py`: real-engine person tiers, catalog projection,
  request scope, actor records, retry identity, malformed wrappers, stream
  revocation, UI wrapping and denied-status exit (DL-499).
- `tests/test_runner_web.py`: the pinned application on a Unix socket,
  actual UI children against an armed engine, refusals before process creation,
  concurrent persons, literal shell characters and startup validation.
- `tests/test_runner_serve.py`: the `serve` and `ui` CLIs: missing socket
  and missing extra, the constructed textual-serve command, loopback bind,
  bind failure, and TUI exit-code propagation. The real server is
  monkeypatched.
- `tests/test_fw_spool.py`: the file-watcher poll spool from which an
  audit re-derives a watch's progress after a restart.
- `tests/test_runtime_state.py`: the state owner and its revisions: frozen
  rows, typed verbs, the timer ordering token, and one increment per
  entity per input.
- `tests/test_capacity_decomposition.py`: the capacity state on the
  entities it describes and the RuntimeState invariants.
- `tests/test_model_harness.py`: the concurrency-model obligations over
  `tests/model_harness.py`, and the seeded fault sweep whose faults must
  all fire.

Shared cores:

- `tests/test_canon.py`: the canonical form, with a golden vector of exact
  bytes and digest.
- `tests/test_estate_manifest.py`: the manifest's refusals and the
  `--manifest` option on each verb that reads the estate, against explicit
  arguments.

Branch gate (DL-269): one test per branch of its module that the other
suites do not reach, each asserting the branch's observable effect:

- `tests/test_oracle_branches.py`, `tests/test_capacity_branches.py`,
  `tests/test_scheduler_branches.py` and `tests/test_control_branches.py`.

Training estate:

- `tests/test_nightbank_example.py`: the estate loads, lints clean, and
  reaches the start-of-day flip on one virtual night, plus the seeded
  interleaving sweep.

## What is not built

- Multihost execution, the remote relay and shared store are outside the product boundary (DL-424); `concurrency-model.md` resolves to [the decision log](docs/decision-log.md).
- Follower mode, `standby check` and the multi-executor rig (DL-230) are outside the product boundary (DL-424).
- Fingerprints on effect tombstones (DL-111) have no subject: effects are outside the engine (DL-425). See [the decision log](docs/decision-log.md).
- The HTTP and WebSocket gateway is an unbuilt [proposal](docs/gateway.md); the built browser path is the [served TUI](docs/runner-design.md#11-ui--one-textual-app-terminal-and-web-e3).
- The decompiler's custom-pattern option (`--patterns` recognizer and
  expander pairs).

Open questions run on documented defaults marked `# PENDING: <label>` in
the code. The AutoSys questions Q3c, Q3d, Q6, Q8b-Q8d, Q10, Q13, Q14, Q15 and Q16 need
a live AutoSys instance; Q6, Q13 and Q14 have no code switch. The resource-manager questions
Qr2-Qr5 are stated in DL-50; DL-247 narrows Qr2. Qr6 is decided: dsl41
keeps its default, and the `queued-recheck` switch selects the vendor's
readings (DL-257). The UC questions U1, U3b and U6b are retired with the
UC backend in 2.0.0. The runner questions E5-E10 are in
[docs/runner-design.md](docs/runner-design.md)
§15. E8's probe is in
[docs/live-instance-runbook.md](docs/live-instance-runbook.md); the others
have none.

## Release

Releases are tag-driven. A push of a tag that matches `v*` starts
[.github/workflows/release.yml](.github/workflows/release.yml).
The workflow runs the whole CI workflow as its first job, checks that the
tag is annotated and names the version in `pyproject.toml`, builds the
sdist and the wheel, exports the locked dependency closure with hashes,
and publishes only those files. Publication uses trusted
publishing (OIDC) in the `pypi` environment, which waits for the owner's
approval. The repository holds no PyPI token. The GitHub release that
follows carries the sdist, the wheel, the two requirements files, their input manifest
and `SHA256SUMS`.
The workflow's header records the one-time trusted-publisher setup on pypi.org.
The package readme is README.md with every relative link rewritten at
build time to the file on `main`, because the PyPI project page cannot
resolve a relative path.

A minor bump (1.3.0 to 1.4.0) carries one or more functional units. A patch
bump (1.3.0 to 1.3.1) carries documentation or a correction with no
behavior change. A module that was never documented as an API may leave the
package inside a minor bump; the tag message names it.

The annotated tag's message is the release note. Its first line is the
summary. Its body states the compatibility facts in the template under
"Make a release" and names any Python module removed from the package.
`deployment-runbook.md` resolves to the operator's
[engine upgrade procedure](docs/deploy.md#upgrade-the-engine).

### Make a release

Start from a clean working tree with `main` pushed. Run the
[full local gates](docs/agent-workflow.md#verify-a-change).
[Integration testing §3](docs/integration-testing.md#3-choose-the-lane-that-exercises-the-boundary)
owns rehearsal lane routing, required-check activation and nightly triage.
Use its linked runbooks for local commands and evidence limits.

The list follows CI, including format checking and the scoped 100% branch
coverage requirement.

Dependency resolution admits registry artifacts at least five days old
(`[tool.uv] exclude-newer`, DL-465). Dependabot version updates use the same
five-day `cooldown.default-days`. Its monthly schedule can leave dependencies
older than five days. uv also delays security fixes, even though Dependabot
exempts security updates from its cooldown.
For an urgent fix, commit a per-package `exclude-newer-package` exception under
`[tool.uv]` in `pyproject.toml` with the regenerated `uv.lock`; a command-line-only
override fails ordinary `--locked` validation.

Set the new version in `pyproject.toml` and run `uv lock`, which writes the
same version into `uv.lock`. `offline-installation.md` resolves to
[package installation](docs/deploy.md#install-the-package-and-unit);
it is not a release input. Build locally and compare the wheel's file list with
the previous release's (`uv build`, then `unzip -Z1` on both): the
difference must be what the tag message is about to say. Commit the two
version files on a branch and open a pull request. `main` takes only a
commit whose pull-request checks passed, by a fast-forward (DL-513):

```sh
git switch -c release-X.Y.Z
git commit pyproject.toml uv.lock \
  -m "chore: X.Y.Z (one-line summary)"
git push -u origin release-X.Y.Z
gh pr create --base main --fill
```

When every check on the pull request is green, fast-forward `main` to that
commit. The commit keeps its hash, so the tag points at the commit the
checks ran on. The chain stops at the first command that fails. If `main`
moved meanwhile, stop. Keep the published head and follow the
[successor procedure](docs/agents/coordination.md#workflow-rules) in rule 5.
Use the replacement branch name in the remaining steps only after its own
review and checks pass (DL-603).

```sh
git fetch origin &&
  git merge-base --is-ancestor origin/main release-X.Y.Z &&
  git push origin release-X.Y.Z:main &&
  git switch main && git rebase origin/main
```

Once `main` holds the commit, the maintainer deletes the branch
(`git branch -d release-X.Y.Z`, then `git push origin --delete release-X.Y.Z`).

Rehearse the release on that commit before you tag it. A manual run of the
workflow from a branch runs `gates` and `build`. It publishes
nothing, whatever its `publish` input says. Publication needs a tag: a tag
push, or a manual run from a tag with `publish` set.

```sh
gh workflow run release.yml --ref main
gh run list --workflow release.yml --limit 1
```

The tag checks in `build` run whenever the ref is a tag, on a push or a
manual run.

No workflow job checks the installed package (DL-529). Check it by hand on
that commit before the tag, in a core-only environment and in one with the
`ui` extra: install the built wheel with its locked closure into a fresh
environment, run `pip check`, run `tests/test_installed_cli.py` with
`DSL41_INSTALLED_EXECUTABLE` naming the installed `dsl41`, and let the
installed engine run one command to SUCCESS.

Build locally first. `dist/` must hold only this build's two files:

```sh
uv build --sdist && uv build --wheel
bash scripts/export-release-inputs.sh dist/*.whl exports
```

Then tag that commit and push the tag. The first `-m` is the summary; the
others state the state-machine version, resume compatibility and wrapper
specification compatibility:

```sh
git tag -a vX.Y.Z -m "X.Y.Z: one-line summary" \
  -m "State-machine version: unchanged (or from N to M)." \
  -m "Resume-safe: yes (or no)." \
  -m "Wrapper spec: unchanged (or which changed)."
git push origin vX.Y.Z
```

The tag must point at the commit that carries the same version in
`pyproject.toml`. The `build` job refuses a tag that disagrees, and a
lightweight one.

Last, approve the deployment: the `publish` job waits in the run's page for
the owner's approval of the `pypi` environment. Then check that the
`release` workflow succeeded, and read the project page at
https://pypi.org/project/dsl41/ and the GitHub release page for the tag.

A local `uv build` writes into the ignored `dist/` directory, and the
exports above into the ignored `exports/` directory. They test the build
only. The workflow is the one publication path.

PyPI refuses a second upload of a version that exists. Do not move a tag
after a successful publish. Release the next patch version instead.

## License

dsl41 is dual-licensed:

- **Open source:** [GNU AGPL-3.0-only](LICENSE). If you distribute modified
  versions, or offer them as a network service, you must offer the complete
  corresponding source under the same terms.
- **Commercial:** organizations that cannot accept AGPL obligations can obtain a
  commercial license — see [COMMERCIAL.md](COMMERCIAL.md).

Copyright (C) 2026 dsl41 authors. External contributions require a signed CLA
that preserves the dual-licensing right. Corpus hygiene rules also apply
(see [LICENSING.md](LICENSING.md)).

_Most of the code is written with the assistance of industrial coding agents —
primarily Anthropic's Claude — while the original ideas and design are my own._
