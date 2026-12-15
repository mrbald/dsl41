# Decision index

This file is generated from the decision log; regenerate it with `uv run python scripts/render_decision_index.py`.

| Entry | Title | Cited by |
| --- | --- | --- |
| DL-01 | New repo, dsl42 as quarry; forcing-function-first design (round-trip + equivalence as honesty checks) instead of constitution-first |  |
| DL-02 | IR is AutoSys-shaped first; vendor neutrality emerges at Layer G |  |
| DL-03 | Feature order: round-trip fidelity -> linter -> Mermaid -> equivalence validator -> DSL (extracted from corpus patterns, not designed up front) | [README.md](../README.md), [docs/ir-design.md](ir-design.md) |
| DL-04 | Kept from dsl42 verbatim: pure compiler, no runtime; failed translation is a loud classified error, never silent loss |  |
| DL-05 | Statement layer = hand scanner (spec: jil-statement-syntax.md); lark only for condition expressions |  |
| DL-06 | Q1 precedence: both candidate grammars ship behind a switch; sentinel test proves they differ; losing rule deleted after live verification | [docs/live-instance-runbook.md](live-instance-runbook.md) |
| DL-07 | passthrough is strict-by-default: unknown attribute = lowering error unless allow-listed as inert (ir-design ss4) | [README.md](../README.md), [docs/authoring.md](authoring.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-08 | UC backend client generated from /resources/openapi.json (UCS-12), not hand-written |  |
| DL-09 | AGPL + commercial dual license; CLA from day one; clean-room corpus policy |  |
| DL-10 | Repo codename dsl41; public product name decided later |  |
| DL-11 | Linter phase readings (lint.py docstring is normative detail): L001 checks local refs against the catalog and cross-instance refs only for a declared xinst... | [docs/ir-design.md](ir-design.md) |
| DL-12 | Derive phase readings (derive.py docstring is normative detail): n() mutex pairs, never components (exclusion is not transitive); the instantaneous... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/ir-design.md](ir-design.md) |
| DL-13 | Oracle phase readings (oracle.py docstring is normative detail): SEM-11 fold gate is literal -- a box cannot complete while any non-bypassed member has not run,... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-14 | Equivalence phase readings (equiv.py docstring is normative detail): tier b enumerates per-job STATE SPACE (status x lookback age buckets x Q2 same-day flag x... | [docs/ir-design.md](ir-design.md) |
| DL-14a | Amendment after the phase-8 adversarial review (both findings were confirmed false-equivalence claims, violating DL-14's own invariant): (1) string-global... |  |
| DL-15 | UC-backend U3-independent slice (backend_uc.py docstring is normative detail): compile_to_uc() raises BlockedOnU3 unconditionally -- emitting records against a... |  |
| DL-16 | UC twin (backend_uc.UcModel/compile_twin + uc_oracle.py; docstrings are normative detail): compile_twin lowers E/A rows to an in-memory UC model (the structure... |  |
| DL-16a | Amendment after the UC-twin adversarial review (three MAJORs, all confirmed): (1) UcEdgeCondition gained `cancelled` -- UC separates Cancelled from Failed... |  |
| DL-17 | DSL phase readings (dsl.py docstring is normative detail): the surface is exactly the four D2-named builders (job/box/sequence/ parallel) plus record... |  |
| DL-18 | Estate-shape hardening | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-19 | `~{$NAME}~` placeholder resolver as a NON-CORE preprocessor (placeholders.py + `dsl41 resolve`, 2026-07-09) |  |
| DL-20 | Estate-scale hardening |  |
| DL-21 | `resources:` job attribute -- the 11.3+ resource-object job side | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-22 | Preprocessing as a first-class CLI step |  |
| DL-23 | `dsl41 lint --suppress CODE` | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md) |
| DL-24 | L015 severity split | [docs/ir-design.md](ir-design.md) |
| DL-25 | Dangling-name audit | [docs/ir-design.md](ir-design.md) |
| DL-26 | L007 vacuous-pin false positive |  |
| DL-27 | `rename_job` recognized at the statement layer | [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-28 | insert_xinst plumbing carried opaquely | [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-29 | Full 12.1 subcommand inventory at the statement layer | [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-30 | Rule 4b: one attribute pair per attribute line, loudly | [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-31 | Mid-line `#` is value text | [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-32 | 12.x attribute lanes completed for CMD/BOX/FW scope | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-33 | success_codes / fail_codes complete the SEM-09 boundary | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-34 | Accepted leniencies vs the 12.x syntax pages |  |
| DL-34a | Adversarial-review addendum |  |
| DL-35 | Viz emits a Markdown report, not a bare Mermaid body |  |
| DL-35a | Adversarial-review addendum |  |
| DL-36 | Calendar exports accepted; L018 dangling-calendar rule | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-37 | Decompiler completeness + parallel() emission |  |
| DL-37a | Adversarial-review addendum |  |
| DL-38 | Closed fold registry: T-001..T-007, opt-out, composition | [docs/citation-index.md](citation-index.md), [docs/ir-design.md](ir-design.md) |
| DL-38a | Adversarial-review addendum |  |
| DL-39 | Job-name identity: semantic (unescaped) everywhere in IR | [docs/control-protocol.md](control-protocol.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/runner-design.md](runner-design.md) |
| DL-40 | Review fixes: wiring name gate, fold-gating contract, worklist completeness |  |
| DL-41 | Runner (phase 11): prod-grade single-node executor as a sans-IO shell over the oracle | [docs/runner-design.md](runner-design.md) |
| DL-41a | Lifecycle amendment: per-run wrapper shim + supervisor tier; E4 dissolved, E7 opened | [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-42 | Lifecycle tier spin-off: extract-on-trigger, not now | [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-43 | Phase 11a landed: engine determinism pins |  |
| DL-44 | Phase 11b landed: lifecycle tier + WAL + resume | [docs/runner-design.md](runner-design.md) |
| DL-45 | Phase 11c landed: scheduler + preflight + control socket + headless CLI | [docs/authoring.md](authoring.md), [docs/blocks/engine-loop.md](blocks/engine-loop.md), [docs/blocks/subscription.md](blocks/subscription.md), [docs/integration-testing.md](integration-testing.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-46 | Phase 11d landed: Textual TUI | [docs/control-protocol.md](control-protocol.md) |
| DL-47 | Phase 11e landed: `serve` verb |  |
| DL-48 | Phase 11f landed: supervisor tier + detached mode | [docs/runner-design.md](runner-design.md) |
| DL-49 | insert_machine virtual/real pools + runner machine resolution | [docs/autosys-semantics.md](autosys-semantics.md), [docs/citation-index.md](citation-index.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-50 | Resource/load manager: the oracle HONORS resources; preflight refuses the unmodelable | [README.md](../README.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/ir-design.md](ir-design.md), [docs/operations.md](operations.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-51 | Reference-of-record: legacy JIL is the input of record, evolved via the Python master, never silently diverged | [docs/ir-design.md](ir-design.md) |
| DL-52 | Explicit machine identity: the runner is TOLD what machine it is; FQDN matching is retired | [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-53 | Open-questions doc sweep: nine of the fifteen parked questions close from public vendor docs | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-54 | Q2/Q3 behavioral unit | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/operations.md](operations.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-55 | U3 base-serializer unit | [docs/ir-design.md](ir-design.md) |
| DL-56 | Runner honors standard calendars; extended stay materialize-only | [docs/autosys-semantics.md](autosys-semantics.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-57 | Extended calendars interpreted: SEM-36..39 doc-freeze, autocal interpreter, IR repeat-key lanes | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-58 | Citation sweep closes Q2b/Q3/Q7/Q8a/Q8e/E11, flips two wrong pins | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-59 | Demo-grade determinism: open-composition refusals become pinned defaults | [docs/autosys-semantics.md](autosys-semantics.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-60 | Q9 resolved at the [F] tier; five export-format compatibility fixes | [docs/autosys-semantics.md](autosys-semantics.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-61 | `dsl41 viz --whole-graph` |  |
| DL-62 | SEM-35 timezone-name resolution: the ujo_timezones ladder + `--timezone-map` | [docs/autosys-semantics.md](autosys-semantics.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-63 | nightbank operator-training sandbox |  |
| DL-64 | operator-visibility batch from the first nightbank training night | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-65 | navigation & observability at estate scale | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-66 | recovery, artifact, and truthfulness hardening | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-67 | the zoomed log is a real pager; operator verbs unreachable while paging |  |
| DL-68 | trigger visibility: what started this job, what starts the next one | [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-69 | Q3d opened — does ON_ICE discard a latched tick | [docs/autosys-semantics.md](autosys-semantics.md), [docs/live-instance-runbook.md](live-instance-runbook.md) |
| DL-70 | viz gains --fixed-scale and a self-contained --html report |  |
| DL-71 | viz gains --explore: an interactive cytoscape.js navigation page |  |
| DL-72 | deduplication and vocabulary: one process-identity module, one status-letter table, one connected-components implementation, one set of public names across the... | [docs/runner-design.md](runner-design.md) |
| DL-73 | IR-F carries conditions as (cond, span) pairs, IR-G edges carry their atom, IR-G stops copying IR-F for the display layer; ir_version 0.1 -> 0.2 | [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-74 | structure: runner.py split along the seams its own test files already used, and the Oracle's capacity subsystem extracted as a _CapacityPool | [docs/runner-design.md](runner-design.md) |
| DL-75 | user surface, citations, and a signal-driven architecture review | [docs/citation-index.md](citation-index.md) |
| DL-76 | the single-chart offline page returns as `--format html-chart` |  |
| DL-77 | the explore page was fatally broken in Safari, and nothing in the suite ever ran it |  |
| DL-78 | the ss10 control plane becomes a module and a frozen document | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-79 | the supervisor lease is fenced by incumbency, not by a label |  |
| DL-80 | the supervisor lease carries an incarnation id |  |
| DL-81 | an explicit start against a live job is no longer silent | [docs/state-machines.md](state-machines.md) |
| DL-82 | StatusStore owns every JobRuntime field and every global |  |
| DL-83 | a signal in the spawn window is retryable, not a no-op; and the state-owner gate derives what it watches |  |
| DL-84 | the concurrency model is frozen: mandatory optimistic locking, globally at-most-once effects, and an operator-owned host lifecycle | [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md) |
| DL-85 | the model harness lands before the code it validates, and an adapter call turns out not to be an effect application |  |
| DL-86 | the state owner: frozen rows, maps that cannot escape, and one verb per kind of change | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/ir-design.md](ir-design.md) |
| DL-87 | every entity carries a revision, and one input moves it at most once | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-88 | the capacity pool gets its own module |  |
| DL-89 | admission lands: one order for every input, and the log becomes a ledger | [docs/blocks/subscription.md](blocks/subscription.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-90 | preconditions become mandatory, and the wire breaks once | [docs/access-model.md](access-model.md), [docs/blocks/admission.md](blocks/admission.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-91 | architecture review | [docs/ir-design.md](ir-design.md) |
| DL-92 | the operator gets the vocabulary S3 built |  |
| DL-93 | how S5 is built, and where host state lives | [docs/citation-index.md](citation-index.md) |
| DL-94 | the routing table lands: four states, three operator verbs, and a drain that holds work instead of losing it | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-95 | the deadman: one interval, one exit, and the two producers the eviction bound was missing |  |
| DL-96 | the effect outbox: intent before the attempt, and the orphaned run that proves why | [docs/runner-design.md](runner-design.md) |
| DL-97 | quarantine gets a producer; the relay does not get built, and why |  |
| DL-98 | architecture review after S5 |  |
| DL-99 | how S6 is built, and where the leader record lives | [docs/blocks/policies.md](blocks/policies.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-100 | election: the lock, the epoch, and the act that used to happen before both | [docs/control-protocol.md](control-protocol.md) |
| DL-101 | the fence: every append re-proves leadership | [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/policies.md](blocks/policies.md) |
| DL-102 | the takeover barrier, and the start that gets re-driven rather than failed | [docs/blocks/admission.md](blocks/admission.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-103 | S6 closes, and the relay's trigger did not fire |  |
| DL-104 | architecture review after S6 |  |
| DL-105 | branch coverage over the concurrency tier, and what asking for it found |  |
| DL-106 | the engine loop and the run lifecycle stop sharing a file | [docs/runner-design.md](runner-design.md) |
| DL-107 | how S7 is built, and what CM-14 can honestly close on one host |  |
| DL-108 | the seeded sweep, and the model that was wrong about the engine | [docs/citation-index.md](citation-index.md) |
| DL-109 | the matrix moves onto the proving ground | [docs/citation-index.md](citation-index.md) |
| DL-110 | a doc that cites a test is held to it |  |
| DL-111 | the spec gets worked examples, and the examples find five things the text was wrong about | [README.md](../README.md), [docs/blocks/admission.md](blocks/admission.md) |
| DL-112 | the layers that were only ever tested by an interpreter meet two processes | [docs/citation-index.md](citation-index.md) |
| DL-113 | run history: a projection, not a new record kind | [docs/citation-index.md](citation-index.md), [docs/runner-design.md](runner-design.md) |
| DL-114 | the period model is frozen | [docs/citation-index.md](citation-index.md) |
| DL-115 | the directory is not the baseline |  |
| DL-116 | the lineage fence |  |
| DL-117 | `baseline_id` is the period's, and derived | [docs/control-protocol.md](control-protocol.md) |
| DL-118 | the atomic `decision` record and control-protocol v3 | [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/subscription.md](blocks/subscription.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-119 | the seal artifact and the canonical form | [docs/citation-index.md](citation-index.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-120 | capacity decomposed | [docs/blocks/capacity.md](blocks/capacity.md), [docs/ir-design.md](ir-design.md), [docs/state-machines.md](state-machines.md) |
| DL-121 | `run_id` is minted in the effect; SPAWN idempotency is durable; FW has a spool |  |
| DL-122 | `catalog_hash` v2, `source_bundle_hash`, `RuntimeProfile` | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-123 | classification, latches, the retry horizon |  |
| DL-124 | the seal operation |  |
| DL-125 | adoption |  |
| DL-126 | `deadman_s` leaves the host semantic projection |  |
| DL-127 | retention floors |  |
| DL-128 | canonical form: "control character" is Unicode Cc | [docs/citation-index.md](citation-index.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-129 | SPAWN idempotency outlives the supervisor, and the watch keeps a log | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-130 | a period gets its name, its inputs and its launch options | [docs/runner-design.md](runner-design.md) |
| DL-131 | the classifier reads a graph nobody had, in two directions | [docs/citation-index.md](citation-index.md) |
| DL-132 | the period writes itself down: one sidecar, and the two functions over it | [docs/state-machines.md](state-machines.md) |
| DL-133 | the period gets a boundary: the anchor, the cutoff, and the three writes that end a period | [docs/blocks/subscription.md](blocks/subscription.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-134 | the estate gets its verbs: the seal an operator runs, the proof that lets a root be archived, and the two ways a root joins a lineage | [docs/runner-design.md](runner-design.md) |
| DL-135 | what may never be deleted, and the subscriber that stopped losing a period | [docs/blocks/subscription.md](blocks/subscription.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/state-machines.md](state-machines.md) |
| DL-136 | the boundary era becomes operable, and one reader stops losing a period | [docs/runner-design.md](runner-design.md) |
| DL-137 | the review after the programme: what ten units of adversarial hardening left behind | [docs/runner-design.md](runner-design.md) |
| DL-138 | the legacy read dialects retire, and the contract that governs the next retirement | [docs/citation-index.md](citation-index.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-139 | one decoder for a decision's effects: run history refuses what `read_outbox` refuses |  |
| DL-140 | an empty map is not "no map": tz_aliases at the wiring boundary |  |
| DL-141 | the estate answers as one: the cross-root walk lands for four verbs | [docs/runner-design.md](runner-design.md) |
| DL-142 | the replay crosses the boundary: `dsl41 journal` walks a lineage |  |
| DL-143 | the night under the boundary: ss14's B1 and B2 are built |  |
| DL-144 | the archive: a seal-only period, by policy, with a receipt in front of it | [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-145 | the review after the reset: what seven units of building left behind | [docs/access-model.md](access-model.md), [docs/blocks/engine-loop.md](blocks/engine-loop.md) |
| DL-146 | three tiers at the perimeter: the access model is designed and the core stays authz-free | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-147 | the conformance round before the freeze: eight review findings, five frozen docs amended, two armed modes named | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-148 | the second conformance round: forty-two findings held over ten passes, four frozen docs amended, the headerless answers enumerated | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-149 | the DL-148 code follow-ups land and the loader's escape class closes whole | [docs/access-model.md](access-model.md) |
| DL-150 | the conformance round over the whole spec set: what eighteen sweeps found, what the code still owes, and what was deliberately left open | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-151 | the DL-150 code ledger is paid: what the fixes closed, what verification refuted, and what stays owed with its blocking question | [docs/access-model.md](access-model.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-152 | the review after the perimeter: what the access work and two conformance rounds left behind | [docs/access-model.md](access-model.md), [docs/ir-design.md](ir-design.md) |
| DL-153 | f()/d() joins the latch discipline: every M04/M05 edge is A-class and the same-cycle detector picks the assumption, never the class | [docs/ir-design.md](ir-design.md) |
| DL-154 | the run_window skip inside a live box is a bypass: the member goes INACTIVE, casts no vote, and the box runs the completion door | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/state-machines.md](state-machines.md) |
| DL-155 | the E10 timezone half closes by citation: a job without a timezone runs on the scheduler's own clock, which the oracle's engine clock already was | [docs/autosys-semantics.md](autosys-semantics.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md) |
| DL-156 | the crash window closes to the fold's own authority: replay's recovered verdicts are read, and records alone refuse to decide | [docs/runner-design.md](runner-design.md) |
| DL-157 | the absent-version question closes: closed artifacts and evidence refuse it by name, the wrapper spool passes it, and the matrix now says so | [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-158 | the operator disarm verb lands: DISARM drops the latch and nothing else | [docs/access-model.md](access-model.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/ir-design.md](ir-design.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-159 | the F2 fixpoint for the split-off inline pair lands: the canonical renderer re-splits the subject, the parser does not change |  |
| DL-160 | the rule-4/4b detector covers continuation lines: the guard runs on the joined value with seeded quote state, date rows stay exempt | [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-161 | rule 5 follows the majority: a whitespace-preceded line-final `/*` opens a multi-line comment, unterminated at EOF is loud, quoting is the glob escape | [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/live-instance-runbook.md](live-instance-runbook.md) |
| DL-162 | the start gate gets one name: four readers stop spelling the same partition and L011 says why it must not | [docs/ir-design.md](ir-design.md) |
| DL-162a | amendment to DL-162, from its own adversarial review: the locality test the four readers shared was unsound, and DL-162 said three things about itself that were... | [docs/ir-design.md](ir-design.md) |
| DL-163 | SEM-35 gets a phase-free home, and the conversion stops being spelled three times | [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md) |
| DL-164 | per-job non-edge constructs get one channel and one report section: M17 joins the bundle ledger, and R-class edges and redesign flags stop double-printing in... |  |
| DL-165 | the lead and replay state-machine-version gates become one door with a mode argument, and the absent-field split between them stays |  |
| DL-166 | the resume tick sweep gets ONE dedup rule, and the seal cannot be its only source |  |
| DL-167 | the review after the tier: eleven findings over the drift since arch-review/2026-08-24, nine acted in three batches, two declined |  |
| DL-168 | a closed artifact is read strict in the JSON sense from its own bytes, and a staged identity strict from its wire payload, at every reader DL-157's row names | [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-169 | the offline seal retry answers from lineage, not from a glob |  |
| DL-170 | SealRequest turns strict; the wire gate keeps its voice, for a reason DL-152's own wording never gave it | [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-171 | the resume target is the lineage's own answer: `Lineage` refuses its own illegal combination, and its two callers stop half-checking it by hand |  |
| DL-172 | the third client folds in beside the other two: presentation stays in the CLI, DL-78's line re-held | [docs/control-protocol.md](control-protocol.md) |
| DL-173 | the credential is one object, stamped in one place |  |
| DL-174 | a journaled adjudication is an accounting: the resume sweep reads its own `drop` records too, and a drop-set frontier stops re-dropping |  |
| DL-175 | the S-EDGE class closes at five sites, and stays open at a sixth its own review found |  |
| DL-176 | the seventh S-EDGE site pays DL-175's own deferred residue: the interactive explore page |  |
| DL-177 | the duplicate-body gate learns its own module, and its own shadow |  |
| DL-178 | the factorization review: each repeated rule gets one owner |  |
| DL-179 | the drift review after the payoff: residue at the edges of shipped merges |  |
| DL-180 | the first field feedback batch: five gaps surfaced by rehearsing a reported double fire | [docs/ir-design.md](ir-design.md) |
| DL-181 | L022, the under-fire twin | [docs/ir-design.md](ir-design.md) |
| DL-182 | PROPOSAL | [docs/runner-design.md](runner-design.md) |
| DL-183 | the DL-75 review over arch-review/2026-08-26..HEAD -- the DL-180..182 window |  |
| DL-184 | (2026-08-31) the DL-182 open items, ruled after a two-round fresh-context adversarial design review (plan and findings on file in the session scratchpad; every... | [docs/blocks/engine-loop.md](blocks/engine-loop.md), [docs/runner-design.md](runner-design.md) |
| DL-185 | the DL-75 review over arch-review/2026-08-28..HEAD -- the DL-184 window |  |
| DL-186 | shared Codex and Claude harness instructions |  |
| DL-187 | operator TUI review follow-up | [docs/access-model.md](access-model.md), [docs/runner-design.md](runner-design.md) |
| DL-188 | the DL-75 review over arch-review/2026-08-31..HEAD -- the DL-187 window |  |
| DL-189 | the decommission review: four cuts, one test gap, eleven scope rows deferred | [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-190 | the explore page collapses boxes, and its focus items trace through them |  |
| DL-191 | the explore page shows the boolean structure of a condition |  |
| DL-192 | the explore page draws the locks |  |
| DL-193 | architecture review after the explore-page window | [docs/ir-design.md](ir-design.md) |
| DL-194 | JIL stays the durable and exchange form; IR-F is the in-process interface |  |
| DL-195 | the release-scope review before 1.4.0: the docs a user reads match the tree, and the release note lives in the tag |  |
| DL-196 | the explore page's navigation is three layers: selection, highlight and visibility |  |
| DL-197 | DL-196 slice (1): a lock hub's menu offers no walk |  |
| DL-198 | DL-196 slice (2): a fold runs no layout, and "arrange" is the one control that moves nodes on purpose |  |
| DL-199 | DL-196 slice (3): the three layers, the toolbar, the menus and find |  |
| DL-200 | DL-196 slice (4): the marquee, Escape, the disabled states and the hints |  |
| DL-201 | the DL-75 review over the navigation remodel, and the rework it asked for |  |
| DL-202 | the browser suite gets a real per-test reset, and can be run in subsets |  |
| DL-203 | the lint rule set is named in pyproject rather than inherited from ruff's default |  |
| DL-204 | the explore page keeps its controls in two compact header rows |  |
| DL-205 | ss14 B2 row 3 pins its instant instead of racing it `test_b2_a_restarted_supervisor_cannot_prove_the_seal` asserted the ss8 reconciliation refusal over a window... | [docs/authoring.md](authoring.md) |
| DL-206 | the hats block holds the core's wiring stanza and nothing else |  |
| DL-207 | `minify` emits a de-identified estate, and an unclassified attribute stops it |  |
| DL-208 | `minify` takes `--properties` like every other catalog-consuming verb |  |
| DL-209 | Simulation closure by classification: the coverage register (S1 of five) | [docs/live-instance-runbook.md](live-instance-runbook.md) |
| DL-210 | Production readiness, first slice: the supervisor survives its clients and its service manager; the TUI survives a period roll |  |
| DL-211 | CI measures coverage once, on the interpreter where measuring is free; the two spin tests stop spinning | [docs/agent-workflow.md](agent-workflow.md), [docs/blocks/engine-loop.md](blocks/engine-loop.md) |
| DL-212 | Preflight names the day the scheduler names: the base zone is the fallback before UTC | [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-213 | Preflight always probes the calendars: the anchor defaults to now | [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-214 | Architecture review of DL-203 through DL-213: twenty findings acted, seven items declined with their re-find triggers |  |
| DL-215 | The release publishes only what passed the CI gates and an installed-artifact smoke test, built from locked inputs |  |
| DL-216 | A client that attempted a write reports any failure as delivered, and the server drops an unterminated request | [docs/control-protocol.md](control-protocol.md) |
| DL-217 | A lost answer is recovered by a pinned exact retry, and a collision says what the id already decided | [docs/blocks/admission.md](blocks/admission.md), [docs/control-protocol.md](control-protocol.md), [docs/gateway.md](gateway.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/state-machines.md](state-machines.md) |
| DL-218 | The deployment example: one launcher holds the command line, the reattach line is the process's own, the units are verified statically, and the service drill is... | [docs/cli-tui-qualification.md](cli-tui-qualification.md) |
| DL-219 | A restoration drill: quiescent backup and restore, over the real machinery, at a fixed path | [docs/cli-tui-qualification.md](cli-tui-qualification.md) |
| DL-220 | Two mypy flags, not `strict`: `warn_return_any` and `disallow_any_generics`, and `list_runs()` returns a typed reply |  |
| DL-221 | Architecture review of DL-215 through DL-220: twenty-four findings acted, five items declined with their re-find triggers |  |
| DL-222 | Actions are pinned to commits and the `pypi` environment requires the owner's approval; a tag ruleset and `skip-existing` are declined |  |
| DL-223 | The service drill and the release rehearsal ran and pass on main; DL-218's NOT RUN is retired |  |
| DL-224 | `run --resume` refuses a root its anchor does not name; DL-219's open item closes | [docs/runner-design.md](runner-design.md) |
| DL-225 | Specification review: one document per pass, present state only, reconciled with the code; per-document stamps and an advisory gate line | [docs/agent-workflow.md](agent-workflow.md), [docs/writing.md](writing.md) |
| DL-226 | Resume kill of a surviving command group is a verified-leader group kill, and E8's TERMINATED pin is vendor-cited | [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-227 | protocol-evolution reconciliation: the absent-version rule is restated per row, and three readers get the refusals the matrix promises | [docs/protocol-evolution.md](protocol-evolution.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-228 | control-protocol reconciliation: the DISARM audit distinction reads the target's revision, the scalar-string rule covers the fields a verb reads, and a... | [docs/control-protocol.md](control-protocol.md) |
| DL-229 | supervisor-protocol reconciliation: nine items ruled | [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-230 | The documentation audit lands: ops-model.md is folded and deleted, agent-harness-review.md is deleted | [README.md](../README.md), [docs/architecture.md](architecture.md), [docs/citation-index.md](citation-index.md), [docs/runner-design.md](runner-design.md) |
| DL-231 | access-model.md is frozen | [docs/access-model.md](access-model.md) |
| DL-232 | concurrency-model reconciliation: a strictly earlier timer goes before a later command, one KILL per run per batch, and a held SPAWN applies only to a job still... | [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/engine-loop.md](blocks/engine-loop.md), [docs/runner-design.md](runner-design.md) |
| DL-233 | The DISARM audit distinction is the trace reason, not the revisions map | [docs/control-protocol.md](control-protocol.md) |
| DL-234 | Supersession is decided before the routing hold, and a run has its one identity from the instant its SPAWN is planned | [docs/blocks/engine-loop.md](blocks/engine-loop.md), [docs/glossary.md](glossary.md) |
| DL-235 | CHANGE_STATUS INACTIVE on a launched run: no KILL, the stale-completion gate rejects a completion whose row is not STARTING or RUNNING, and the state-machine... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-236 | The workflow examples get an opt-in integration lane at the operator's interfaces | [docs/agent-workflow.md](agent-workflow.md) |
| DL-237 | Joint review of the workflow examples: what was fixed and what stands | [README.md](../README.md) |
| DL-238 | CLI help is user prose; design citations live in code comments |  |
| DL-239 | Repository links in README.md are relative; the package readme rewrites them at build time | [README.md](../README.md) |
| DL-240 | Real execution refuses three carried-but-unapplied inputs at preflight: envvars, $$-global substitution, chk_files | [docs/autosys-semantics.md](autosys-semantics.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-241 | `term_run_time: 0` arms no timer; it means no run-time limit | [docs/autosys-semantics.md](autosys-semantics.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-242 | Box-cycle state: a box start resets its members, an operator's INACTIVE resolves a member and cascades from a box, and an idle box ignores INACTIVE members | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-243 | ON_NOEXEC as an event-time INACTIVE transition, the ON_ICE ordinary-atom truth table, and FORCE_STARTJOB clearing ON_ICE/ON_HOLD on a non-live job | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-244 | An unspecified holiday action makes a holcal date a non-workday regardless of its weekday, and WORKDAYS excludes it too | [docs/autosys-semantics.md](autosys-semantics.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-245 | Scanner inventory gains update_blob/update_glob; a literal auto_blobt blob region stops a phantom statement | [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-246 | run_window at box start and for standalone jobs: a box start decides a waiting member's window disposition, and a standalone skip moves the job to INACTIVE | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-247 | Machine load is checked only for a positive priority but held by every start, and a load waiter blocks lower priorities on its machine | [README.md](../README.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-248 | A relative must_complete deadline belongs to the schedule slot: the tick arms it at tick plus that slot's offset, and a single relative must-time offset also... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-249 | run_window endpoints across a DST change follow the vendor's rules | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-250 | Vendor support limits and evidence for pinned defaults, with no behavior change; Q11 opens for the WEKR reading | [docs/autosys-semantics.md](autosys-semantics.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-251 | Escaped-colon time values accepted; must_*_times above 23:59 stays a refusal, now named | [docs/autosys-semantics.md](autosys-semantics.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-252 | Semantic switches: production-selectable readings, first switch ice-lookback; negative exit codes refused with their reason | [README.md](../README.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-253 | Absolute must_start_times and must_complete_times are accepted over 00:00-71:59 and armed as alarms; must_start arms one deadline at a time | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-254 | ON_ICE, ON_HOLD and ON_NOEXEC are ignored where the vendor says they are | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-255 | A job waiting on a named resource blocks lower priorities that name it | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-256 | Renewable FREE follows the vendor default; held units, RELEASE_RESOURCE and the FORCE_STARTJOB reuse rule | [docs/access-model.md](access-model.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-257 | Semantic switch queued-recheck: what a job leaving QUE_WAIT re-checks, the vendor's EvaluateQueuedJobStarts; default 0 | [README.md](../README.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-258 | `fw-existence` switch: the vendor's immediate-completion reading for an FW job with no minimum size, selectable | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-259 | WEKR selects a week of the year; the wekr-first-week switch places week 1; Q11 closed | [docs/autosys-semantics.md](autosys-semantics.md), [docs/citation-index.md](citation-index.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-260 | Start times follow the vendor's DST rules by default; fold=0 stays selectable as `dst-start-times=fold0` | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-261 | Production paths run under the pinned switches |  |
| DL-262 | Review by change class, single-ruling escalation, and narrower peer passes | [docs/agents/coordination.md](agents/coordination.md) |
| DL-263 | Anchor and claim reads are strict | [docs/protocol-evolution.md](protocol-evolution.md), [docs/risk-map.md](risk-map.md) |
| DL-264 | CHANGE_STATUS refuses a status the oracle cannot inject | [docs/blocks/capacity.md](blocks/capacity.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/control-protocol.md](control-protocol.md), [docs/state-machines.md](state-machines.md) |
| DL-265 | Subprocess coverage is measured and reported | [README.md](../README.md), [docs/agent-workflow.md](agent-workflow.md) |
| DL-266 | Managed backup quiescence, one upgrade table, and a local service drill |  |
| DL-267 | A stalled subscriber is removed at a fixed byte budget | [README.md](../README.md), [docs/blocks/subscription.md](blocks/subscription.md), [docs/control-protocol.md](control-protocol.md), [docs/gateway.md](gateway.md), [docs/state-machines.md](state-machines.md) |
| DL-268 | An operator path at the front of the runbook, a retirement procedure and a monitoring recipe | [docs/integration-testing-inventory.md](integration-testing-inventory.md) |
| DL-269 | The branch gate covers the state-machine modules | [README.md](../README.md) |
| DL-270 | The release note answers the upgrade rows, and the integration's corrections |  |
| DL-271 | The drill's steps run unprivileged with sudo, locally as on the runner |  |
| DL-272 | Every `ok: false` control answer carries a stable `code`, and a rejected decision stores it | [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/blocks/admission.md](blocks/admission.md), [docs/control-protocol.md](control-protocol.md), [docs/gateway.md](gateway.md), [docs/glossary.md](glossary.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-273 | An HTTP and WebSocket gateway is specified as proposed | [docs/architecture.md](architecture.md), [docs/glossary.md](glossary.md) |
| DL-274 | A seal fail-stops on an attempt it has not fully applied, a failed WAL append, or an engine-made input it cannot admit | [docs/architecture.md](architecture.md), [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/control-protocol.md](control-protocol.md), [docs/glossary.md](glossary.md) |
| DL-275 | Signal handlers are armed before a socket is published | [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/risk-map.md](risk-map.md) |
| DL-276 | A generated index of the decision log | [README.md](../README.md) |
| DL-277 | The architecture gate checks that cited modules exist and that the README's source map is complete |  |
| DL-278 | A rolled root whose only segment is torn has an operator recipe |  |
| DL-279 | A review pack for human readers: an architecture overview, a glossary, a risk map and block cards, which link the rules instead of restating them |  |
| DL-280 | The registry names the wired component that reads a switch, and the engine holds a wired adapter to the switches it reads | [docs/runner-design.md](runner-design.md) |
| DL-281 | The ON_ICE atom row is one helper, and lint reads an ON_NOEXEC predecessor through its bypass | [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md) |
| DL-282 | Architecture review of 2026-10-05: what was acted on and what was declined |  |
| DL-283 | The architecture baseline is re-armed after the review of 2026-10-05 |  |
| DL-284 | Runner contracts and comments match the code; two entries are narrowed | [docs/blocks/engine-loop.md](blocks/engine-loop.md) |
| DL-285 | An ON_ICE on a member that has not run re-runs its RUNNING box's completion check | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md) |
| DL-286 | A circular wait over held units is a stated limit | [docs/blocks/capacity.md](blocks/capacity.md), [docs/risk-map.md](risk-map.md) |
| DL-287 | Preflight refuses FREE=Y and FREE=A on a depletable resource | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/citation-index.md](citation-index.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-288 | The UC backend and Q12 are descoped until further notice | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/citation-index.md](citation-index.md), [docs/integration-testing.md](integration-testing.md), [docs/live-instance-runbook.md](live-instance-runbook.md) |
| DL-289 | Runner state machines get transition tables, and a gate requires every transition to be taken by a test | [docs/citation-index.md](citation-index.md), [docs/risk-map.md](risk-map.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-290 | The anchor head and the period row are state machines, and an undeclared move refuses the boundary operation before any write |  |
| DL-291 | The supervisor tier is three state machines, and lease renewal never stops while the client is open |  |
| DL-292 | A control input is dry-applied before it is admitted, a transition violation has one channel and one policy, and a replayed fault names its input | [docs/control-protocol.md](control-protocol.md), [docs/risk-map.md](risk-map.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-293 | The oracle's job lifecycle, flags, holding and assembly are state machines, and every ignored event is a declared internal transition | [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-294 | The supervisor, the wrapper and process identity join the 100% branch gate | [docs/blocks/wrapper.md](blocks/wrapper.md) |
| DL-295 | The engine tier is five state machines, the outbox refuses a second outcome, and a second seal request is refused while a boundary is in flight | [docs/control-protocol.md](control-protocol.md) |
| DL-296 | Every state machine has an exhaustive event-by-state test | [docs/statechart-engine.md](statechart-engine.md) |
| DL-297 | The `engine:` request-id prefix is reserved, and the integration's contract corrections | [docs/control-protocol.md](control-protocol.md) |
| DL-298 | Seven more modules join the 100% branch gate | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/blocks/scheduler.md](blocks/scheduler.md) |
| DL-299 | The engine-side supervisor adapters join the 100% branch gate, and two resource leaks are closed | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/wrapper.md](blocks/wrapper.md) |
| DL-300 | Four supervisor and wrapper fixes: a stopped command is not an exit, a lease with no representable expiry changes nothing, nothing is dispatched while shutting... | [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-301 | A member taken off ice in a running box sits out that run, and box_terminator fires on TERMINATED as well as FAILURE; both are switches |  |
| DL-302 | Block cards link the generated state machines; a state diagram appears only where a declared machine backs it |  |
| DL-303 | The service drill covers the upgrade rollbacks, stop and recover, configure, every monitoring command, and a SIGKILL of either unit |  |
| DL-304 | A box whose start leaves no member in the run completes at its start; an iced member is out only when nothing inside it runs; a nested re-trigger loop is... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-305 | A leaked file, socket, transport or child process fails the test suite; two production leaks closed |  |
| DL-306 | The engine and every replay fit Python's recursion limit to the estate, so a long instant cascade no longer crash-loops replay | [docs/risk-map.md](risk-map.md) |
| DL-307 | The architecture review of 2026-10-07 is closed: what was acted on, declined and left open, and the standby requirements | [docs/risk-map.md](risk-map.md) |
| DL-308 | The service drill passes on GitHub with the steps DL-303 added, and the risk map is measured on main |  |
| DL-309 | A completed box keeps its status through an iced member, and the walk from a job up to its boxes is bound to their runs (state machine 20) | [docs/autosys-semantics.md](autosys-semantics.md) |
| DL-310 | A period's per-input cost no longer grows with the period, and a trace call costs what it returns | [docs/runner-design.md](runner-design.md) |
| DL-311 | access-model: `release-held` and `supervise start` get their tiers, and the perimeter journal's directory fsync is stated as the code does it | [docs/access-model.md](access-model.md) |
| DL-312 | period-model: the anchor's local-filesystem check and the seal's quiesce wait, stated as the code does them |  |
| DL-313 | At resume a held file-watcher start stays held, and a pending start counts only for its own run |  |
| DL-314 | Small runner fixes from the spec reviews: the wrapper spec is written whole, an oversized grace is bad_spec, and the perimeter journal's name is made durable | [docs/access-model.md](access-model.md) |
| DL-315 | At resume a recovered start is committed, and a start whose SPAWN was retired stays as the live engine left it | [docs/runner-design.md](runner-design.md) |
| DL-316 | Lint L023: a schedule time that a DST change moves, drops, repeats or merges |  |
| DL-317 | The tested size: a 200-job estate on a virtual and a real clock, what it costs, and the limits that follow |  |
| DL-318 | A DST and midnight drill runs the real runner on a fast fake clock, and L023 names every opening of a window with its day and pass | [docs/ir-design.md](ir-design.md) |
| DL-319 | The runbook requires an init that reaps orphaned processes, and lint and rehearse take the launcher's zone |  |
| DL-320 | An engine-made input whose apply raises is quarantined, or stops the engine before it is logged | [docs/control-protocol.md](control-protocol.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-321 | The wrapper and the supervisor wake at a signal's delivery, so a command's exit is never missed |  |
| DL-322 | The liveness check counts an exited, unreaped process as dead | [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-323 | The architecture review of 2026-10-11 is closed: the quarantine rule has one copy, and the engine keeps one list per kind of lost input |  |
| DL-324 | Runner state machines become declared, executable statecharts under one engine contract | [docs/statechart-engine.md](statechart-engine.md) |
| DL-325 | The statechart executor, its gate and its generated completeness test; a statechart error stops the tier with exit 7 |  |
| DL-326 | The supervisor's lease is the first machine the statechart executor runs | [docs/statechart-engine.md](statechart-engine.md) |
| DL-327 | The seal boundary runs on the statechart executor; a statechart error in a seal stops the engine with exit 7 | [docs/statechart-engine.md](statechart-engine.md) |
| DL-328 | The supervisor's lifecycle runs on the statechart executor; the fence rule has one copy | [docs/statechart-engine.md](statechart-engine.md) |
| DL-329 | The subscribe feed runs on the statechart executor; a statechart error in a control handler stops the engine with exit 7 | [docs/statechart-engine.md](statechart-engine.md) |
| DL-330 | The supervisor client runs on the statechart executor; a statechart error on its path stops the engine with exit 7 | [docs/statechart-engine.md](statechart-engine.md) |
| DL-331 | The effect runs on the statechart executor: one instance per open effect, forgotten at its outcome | [docs/statechart-engine.md](statechart-engine.md) |
| DL-332 | The statechart executor plans each external row once per chart |  |
| DL-333 | The host routing row runs on the statechart executor: the state owner has its own executor, rebuilt from its rows | [docs/statechart-engine.md](statechart-engine.md) |
| DL-334 | The admission of one request id runs on the statechart executor: the instance is the in-flight window, from the attempt line to the decision | [docs/blocks/admission.md](blocks/admission.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-335 | The state owner's assembly runs on the statechart executor; the executor gains a selection read | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-336 | The anchor's head and period rows run on the statechart executor: a durable file no process owns gets its executor per move | [docs/statechart-engine.md](statechart-engine.md) |
| DL-337 | The composite job statechart, declared and checked against the three job tables, not yet driven | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/citation-index.md](citation-index.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-338 | The oracle's old-versus-new harness: a lockstep driver, generated estates and the switch matrix, proven on the oracle against itself | [docs/statechart-engine.md](statechart-engine.md) |
| DL-339 | The statechart executor forks: a copy that shares immutable instance records until a dispatch writes one | [docs/statechart-engine.md](statechart-engine.md) |
| DL-340 | Oracle defects the job chart's declaration exposed: the member of a box restarted by its own completion, and the carried rescan timer of a job the catalog no... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-341 | The second oracle begins: a chart oracle beside the old one, with one job instance per row on the state owner's executor, and the STATUS family decided by the... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-342 | The start family is decided by the job chart: every attempt to start a job is one `start` on the job's instance, with lazy payload facts, the per-job start... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-343 | The kill family and the TIMER input are decided by the job chart: KILLJOB, the term_run_time alarm and a deferred start's replay, with the deadline alarms... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-344 | The flag family is decided by the job chart: ice, hold, noexec and disarm, and the status consequences a flag move fires; the payload facts move to their own... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-345 | RELEASE_RESOURCE and the readmission are decided by the job chart; the queue's scan addresses only a queued row, a defect the chart's declaration exposed, and... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-346 | The box rules are decided by the job chart under today's cascade order: the member moments, the box moments down, the period opening and the ancestors'... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-347 | A box's ON_NOEXEC on the jobs it contains is declared on the job chart as the twin of the box taken off, and the chart module is split by concern | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-348 | A box's end kills its job_terminator members only while the run that ended is still the box's run, a defect the worklist's design exposed, and the state-machine... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-349 | Three shapes of the job chart's start under today's cascade order: the release policy as a fact of the settlement, an owed settlement as a verdict row, and an... | [docs/citation-index.md](citation-index.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-350 | The oracle's cascade runs on the executor's worklist: a per-microstep hook writes each fired row's moves, every continuation site is a chained self-event, the... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/citation-index.md](citation-index.md), [docs/ir-design.md](ir-design.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-351 | The engine runs the chart oracle: golden per-input digests recorded from the old oracle prove it equal, a per-root item cap scaled by the estate's size stops a... | [README.md](../README.md), [docs/agent-workflow.md](agent-workflow.md), [docs/risk-map.md](risk-map.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-352 | One oracle: the chart oracle takes the name `Oracle`, the old oracle's bodies and the harness that paired the two leave, and the oracle is laid out as one chain... | [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-353 | The job's transition tables leave and the chart is registered: the store's verbs write the chart's moves unchecked, the transition gate covers the job chart... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/citation-index.md](citation-index.md), [docs/control-protocol.md](control-protocol.md), [docs/risk-map.md](risk-map.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-354 | The suite runs on four workers: test overlap measured and not cut, pytest-xdist adopted under DL-211's revisit clause, the transition hits recorded by the... | [docs/agent-workflow.md](agent-workflow.md) |
| DL-355 | Each test is checked for leaked global process state: a test that leaves it changed fails at its own teardown, naming the state before and after, and this check... | [docs/agent-workflow.md](agent-workflow.md) |
| DL-356 | The architecture review at dd8e774 lands: each rule the oracle wrote twice has one home, the job chart's handlers are named tables, the re-export layer and the... | [docs/statechart-engine.md](statechart-engine.md) |
| DL-357 | The lifeline pipe is the wrapper's only parent-death guard | [docs/runner-design.md](runner-design.md) |
| DL-358 | A roll that meets another root's claim names the claim's holder |  |
| DL-359 | A kill during a CMD adapter's spawn stops what the spawn started | [docs/blocks/attempts.md](blocks/attempts.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-360 | Three box and queue defects the reviews recorded leave the oracle: a re-queue takes a new rank, an ancestor's reset stops the job_terminator cascade, and the... | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-361 | The architecture review at 236c34d lands: one cancel helper, one refusal shape, a named seal exit, the box-run test in one place; the fold's single pass and the... |  |
| DL-362 | The comment and docstring diet: a comment states the rule and cites its entry, never what changed; two deterministic gates hold the line | [docs/agent-workflow.md](agent-workflow.md) |
| DL-363 | Four handler decisions of the job chart become rows: `start admitted` takes one row per admitting verdict, the flag rows of a waiter take their own rows, the... |  |
| DL-364 | A completion item carries the payload of the microstep that completed its state, and the job chart's ADMITTED is a transient state left by its completion: its... | [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-365 | A flag that nothing fires on is a fact, not a region: the scheduled tick's arm leaves the job chart's `flags` region and is a fact of the payloads whose rows... | [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-366 | The status write is the status leaf's entry action: each status leaf of the job chart reports the status it is on entry, the hook writes it with the line the... |  |
| DL-368 | A rule is written once, at the source the hierarchy gives it: the job chart's per-leaf copies of one rule become one row at the superstate of the statuses it... |  |
| DL-369 | A chained item names its cause: the job chart's `flag moved` and its `cause` field become two events, `ice moved` and `noexec moved`, each status row that read... |  |
| DL-370 | A condition the rule reads has a name, and a guard that is another's negation or conjunction is written from it: the job chart's start rule names its gates and... | [docs/statechart-engine.md](statechart-engine.md) |
| DL-371 | A phase of a cascade that decides after a wait is a state with an entry action and a completion row: a RUNNING box's completion door becomes RUNNING's region... | [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-372 | The queue's scan is one declared coordinator: the `queue_scan` chart, one instance per oracle on the jobs' executor, whose states wait for each readmission's... | [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-373 | A rule of `runtime_assembly` is written once at the source the hierarchy gives it: the phases group as `unbuilt`, `open` and `built`, a rule every member of a... |  |
| DL-374 | A rule of `supervisor_client` is written once at the source the hierarchy gives it: `alive` holds every state but `closed` and `down` the two with no live... |  |
| DL-375 | A rule of `host` is written once at the source the hierarchy gives it, and the gate reads the chart with the engine's selection read: host.08 and host.09 are... |  |
| DL-376 | Every write of `host` is an intent the chart reports: each leaf's entry action reports the state write, the moving rows' actions report the row's other writes,... |  |
| DL-377 | The seal boundary's exit is its final state's entry action: `sealed`, `aborted` and `stopped` each report the one `SealExit` of their state, and `stopped` notes... |  |
| DL-378 | Teardown's ownership is the chart's: a teardown row per source state, in three ownership classes, each row reporting its class's unlink; the start verdict is... |  |
| DL-379 | An entry holds the decision and its reasons, and the process record lives in the PR; entries from DL-380 on have a line ceiling, and the entries from DL-324 on... | [docs/citation-index.md](citation-index.md) |
| DL-380 | An instance whose active leaves are all final ignores an event for which no region's walk ends in a row or a deferral: the outcome is `fired` with no row,... | [docs/statechart-engine.md](statechart-engine.md) |
| DL-381 | Explore offers Orthogonal and Bezier edge styles under View |  |
| DL-382 | Explore can draw ELK's calculated edge routes |  |
| DL-383 | Explore reports route freshness and recovers settled layout failures |  |
| DL-384 | Explore separates compact node bodies from contextual names |  |
| DL-385 | Explore imports offline snapshots without changing graph facts |  |
| DL-386 | Explore name callouts avoid open details when space permits |  |
| DL-387 | A standalone helper converts one bounded AutoSys summary table |  |
| DL-388 | Vendor hooks are readable patches over exact prebuilt inputs |  |
| DL-389 | Offline candidates are manufactured at their final paths | [docs/deploy.md](deploy.md) |
| DL-390 | Maintenance is a guarded supervisor operation | [docs/authoring.md](authoring.md) |
| DL-391 | TUI mutations retain their exact recovery envelope | [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md) |
| DL-392 | Blocking supervisor requests have one monotonic deadline |  |
| DL-393 | TUI recovery pins the running Python launch path | [docs/cli-tui-qualification.md](cli-tui-qualification.md) |
| DL-394 | Forced maintenance waits for each whole command group | [docs/authoring.md](authoring.md) |
| DL-395 | Opus reviews multi-file changes, Astra joins semantic and integration ones, Sol builds bounded edge code, and Fable only advises |  |
| DL-396 | A detached launch names how it gets its supervisor: attach or spawn | [docs/runner-design.md](runner-design.md) |
| DL-397 | Offline manufacturing consumes bound release exports |  |
| DL-398 | One verb stops a shape 1 estate: `dsl41 estate quiesce` |  |
| DL-399 | Maintenance admission checks identity, containment and exit policy; the stop guard is checked at start |  |
| DL-400 | A supervisor statechart error keeps exit 7 |  |
| DL-401 | Maintenance is a queryable operation: admission answers at once, the loop runs it, `maintenance.json` records it | [docs/authoring.md](authoring.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-402 | The example launcher passes `--supervisor attach` only to a `dsl41` whose `run` accepts it; the supervisor logs the busctl read of its exit policy |  |
| DL-403 | A `setsid` escapee is a stated limit of process-group containment, not a hardening to build | [docs/authoring.md](authoring.md), [docs/runner-design.md](runner-design.md) |
| DL-404 | Recoverable file processing is a building block of two ordinary jobs, a contract and an operator interface, qualified through slice 3 | [README.md](../README.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-405 | A human-facing document is written for one of five readers under docs/writing.md; the reader-docs skill is the procedure | [README.md](../README.md), [docs/writing.md](writing.md) |
| DL-406 | docs/writing.md states the project's own reader rules and names no standard; eight rules are added | [docs/writing.md](writing.md) |
| DL-407 | The estate manifest, `estate.toml`, is the application's one declaration of its estate inputs; `dsl41 estate args` is the one builder of the verbs' arguments | [docs/authoring.md](authoring.md) |
| DL-408 | The site package is the infrastructure and keeps fixed what a JIL release runs within; a JIL release is the application's and travels on its own train through... |  |
| DL-409 | A lease renewal with no reply within ten seconds is a failed renewal |  |
| DL-410 | A decompiled estate is a Python module that declares `estate()`, and `dsl41 build` renders it | [docs/authoring.md](authoring.md), [docs/ir-design.md](ir-design.md) |
| DL-411 | Slice 4 of DL-404's plan is built: one supported composition call and one packaged worker command |  |
| DL-412 | The release train is the dsl41 verb group `dsl41 release prepare\|apply\|resume\|rollback\| status`; the example helper is gone | [docs/access-model.md](access-model.md) |
| DL-413 | `dsl41 estate build` assembles the release directory from a manifest and its Python modules, and `dsl41 estate diff` compares two releases by the seal's... | [docs/authoring.md](authoring.md) |
| DL-414 | The supervisor unit keeps `RefuseManualStop=yes`; configuration management stops an estate with `dsl41 estate quiesce` |  |
| DL-415 | Eleven workflow rules bind every agent session, and CI classifies a change as docs-only or code |  |
| DL-418 | A decompiled estate may be a package with one module per JIL file, and `decompile --params` adds a `Params` dataclass | [docs/authoring.md](authoring.md) |
| DL-417 | The file-processing example estate runs under the real engine and supervisor, with REARM as its activation, and the README's exercise runs it as printed |  |
| DL-416 | A host signal drains the supervisor, and the stop guard is gone | [docs/authoring.md](authoring.md) |
| DL-419 | A retained runtime's bytecode cache is checked against its retained source, and a matching cache is accepted |  |
| DL-420 | The architecture review at a8a9968 lands: each release concept has one home, the service side reads the run root through the package's readers, and the horizon... |  |
| DL-421 | access-model: the release and estate verbs get their tiers, and the release train's sudo grant is a door of its own, outside the gate | [docs/access-model.md](access-model.md) |
| DL-422 | The six estate verbs read the manifest through `--manifest`; `estate args` and its `eval` are gone | [docs/access-model.md](access-model.md), [docs/authoring.md](authoring.md) |
| DL-423 | Release verbs read from their command line: `rollback NAME`, `requalify NAME`, and the OFF_HOLD sweep is `off-hold-all` | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/operations.md](operations.md) |
| DL-424 | The 2.0.0 charter: three things, a production ceiling, and the owner's rulings | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/agent-workflow.md](agent-workflow.md), [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/README.md](blocks/README.md), [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/policies.md](blocks/policies.md), [docs/blocks/scheduler.md](blocks/scheduler.md), [docs/blocks/subscription.md](blocks/subscription.md), [docs/blocks/update.md](blocks/update.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/citation-index.md](citation-index.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/gateway.md](gateway.md), [docs/glossary.md](glossary.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/integration-testing.md](integration-testing.md), [docs/ir-design.md](ir-design.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/risk-map.md](risk-map.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-425 | Hosts, effects and the epoch leave the engine; the dispatch record precedes the launch | [README.md](../README.md), [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/integration-testing.md](integration-testing.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-426 | The attempt and engine lifecycle tiers; an attempt settles only when its plan is done | [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/policies.md](blocks/policies.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-427 | The update machine, its admission and its application, unwired; one update in flight | [docs/access-model.md](access-model.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-428 | The store replaces the journal; `run` resumes by default; the segment record is cut | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/admission.md](blocks/admission.md), [docs/blocks/box-execution.md](blocks/box-execution.md), [docs/blocks/capacity.md](blocks/capacity.md), [docs/blocks/job-lifecycle.md](blocks/job-lifecycle.md), [docs/blocks/subscription.md](blocks/subscription.md), [docs/control-protocol.md](control-protocol.md), [docs/glossary.md](glossary.md), [docs/integration-testing.md](integration-testing.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-429 | The attempt and engine lifecycle tiers run the engine's stops; `engine stop`; the interruption hold is one oracle transition | [docs/access-model.md](access-model.md), [docs/authoring.md](authoring.md), [docs/control-protocol.md](control-protocol.md), [docs/integration-testing.md](integration-testing.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-430 | Review rounds: a shape note before long rework; a fresh final review after it |  |
| DL-431 | The process cookie and the leak rule: a process left behind when the command exits is a leak, terminated by default | [docs/authoring.md](authoring.md), [docs/integration-testing.md](integration-testing.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-432 | The update machine wired: `dsl41 reread` and `dsl41 update` apply a stored plan to the running engine, stopping only the jobs it changes or removes | [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/integration-testing.md](integration-testing.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-433 | The restart is the live engine starting with a non-empty state | [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/update.md](blocks/update.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/integration-testing.md](integration-testing.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-434 | `CLAUDE.md` and the skill bodies count as docs in the docs-only classification | [docs/agent-workflow.md](agent-workflow.md), [docs/agents/coordination.md](agents/coordination.md) |
| DL-435 | A backward step of the wall clock never refuses an input or stops the engine | [docs/authoring.md](authoring.md), [docs/integration-testing.md](integration-testing.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-436 | The Linux cookie scan runs without pidfd support | [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-437 | One main config: include globs collapse every estate input into one catalog, with an explicit lint policy | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/integration-testing.md](integration-testing.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-438 | Stored configurations keep catalog job order | [docs/integration-testing.md](integration-testing.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-439 | The Packager builds and installs the runtime package and site service configuration | [README.md](../README.md), [docs/deploy.md](deploy.md), [docs/integration-testing.md](integration-testing.md), [docs/writing.md](writing.md) |
| DL-440 | The owner approves operating model v3, with explicit role limits and owner escalations | [docs/agent-workflow.md](agent-workflow.md) |
| DL-441 | Rehearsals run on code PRs and nightly with isolated local lanes | [docs/integration-testing.md](integration-testing.md) |
| DL-442 | Rebase the train tip with strict tested-base protection | [docs/agents/coordination.md](agents/coordination.md) |
| DL-443 | Genesis requires absence of surviving runtime evidence | [docs/deploy.md](deploy.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/runner-design.md](runner-design.md) |
| DL-444 | Wrapper refusals and quarantine group cleanup | [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-445 | Root-local output, access receipts and legacy state also witness prior execution | [docs/deploy.md](deploy.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/runner-design.md](runner-design.md) |
| DL-446 | The site status hook observes committed live transitions with bounded best-effort delivery | [README.md](../README.md), [docs/deploy.md](deploy.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-447 | Durable runtime variables and stream paths | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-448 | Reader-document procedures are SHOULD defaults | [docs/writing.md](writing.md) |
| DL-457 | Repairs after a failed gate count as rework; only the owner expands scope |  |
| DL-458 | Release work follows owner items one by one; release items are planned first | [docs/agent-workflow.md](agent-workflow.md), [docs/agents/design.md](agents/design.md) |
| DL-459 | Job control socket environment | [docs/authoring.md](authoring.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-460 | Output redirection prefixes | [docs/authoring.md](authoring.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-461 | Wildcard file watchers use durable pathname samples | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-462 | KILLJOB sends INT then KILL; one-command overrides use control v4 | [docs/authoring.md](authoring.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-463 | Socket-owned reread and update | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/blocks/README.md](blocks/README.md), [docs/blocks/update.md](blocks/update.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/incident-triage.md](incident-triage.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-465 | Five-day dependency cooldown | [README.md](../README.md) |
| DL-466 | Known but unsupported input warnings | [docs/authoring.md](authoring.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-467 | Sampled file watchers keep sampling across target edits | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-468 | Restart keeps applied IR across compatible patch releases | [docs/autosys-semantics.md](autosys-semantics.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-469 | Apply bounded attribute policy | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-470 | Check the diagnosis when offering a defect remedy | [docs/agents/design.md](agents/design.md) |
| DL-471 | Root `TODO.md` counts as docs; superseded PR CI runs are cancelled | [docs/agent-workflow.md](agent-workflow.md), [docs/agents/coordination.md](agents/coordination.md), [docs/integration-testing.md](integration-testing.md) |
| DL-472 | Reuse document owners and keep transient reports outside checkouts | [docs/agents/design.md](agents/design.md), [docs/writing.md](writing.md) |
| DL-473 | Full host-local timestamps in the TUI and query status | [README.md](../README.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-474 | Upgrade advice preserves the run root | [docs/deploy.md](deploy.md) |
| DL-475 | Preparation failures carry a bounded tail of the worker's error output | [docs/runner-design.md](runner-design.md) |
| DL-476 | A restart reports missed scheduled starts as one total and one line per job | [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-477 | Two names for one zone count as one city candidate | [docs/autosys-semantics.md](autosys-semantics.md), [docs/deploy.md](deploy.md), [docs/live-instance-runbook.md](live-instance-runbook.md), [docs/runner-design.md](runner-design.md) |
| DL-478 | An update that finds nothing changed applies nothing | [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-479 | The refusal for a timezone missing from a supplied map says what to add |  |
| DL-480 | The terminal UI prints a repeated scheduler refusal once and counts the rest | [docs/runner-design.md](runner-design.md) |
| DL-481 | The project version is 2.0.0 and `dsl41 --version` prints it |  |
| DL-482 | `query status`, `reread` and `update` print focused text; neutral is the per-job view | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-483 | Start and reread count lint findings; the missed-start report leaves armed holds out | [docs/authoring.md](authoring.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/ir-design.md](ir-design.md), [docs/operations.md](operations.md), [docs/runner-design.md](runner-design.md) |
| DL-484 | The oracle stamps a refused start's origin; details and rehearsal count them | [docs/ir-design.md](ir-design.md) |
| DL-485 | A command job's `n_retrys` reruns a failed try inside the same run | [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-486 | Reread and update read only a main config; reload plan version 1 is retired | [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-487 | The UPDATE chart declares the box stop: STOPPING holds WAITING and ENDING_BOXES | [docs/statechart-engine.md](statechart-engine.md) |
| DL-488 | The UPDATE chart's apply row names the whole sequence after the box stop | [docs/blocks/update.md](blocks/update.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-489 | An update's intent records its box roots, and recovery restarts those boxes | [docs/blocks/update.md](blocks/update.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-490 | The reread forecast labels a box restart as the update carries it out |  |
| DL-491 | Behavior is read from charts and pure functions; a case can occur only from validated input | [docs/agent-workflow.md](agent-workflow.md), [docs/agents/design.md](agents/design.md), [docs/agents/review.md](agents/review.md) |
| DL-492 | The engine's shell, site profile, default stream mode and a job's `ulimit` take effect on the launch | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/ir-design.md](ir-design.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-493 | In the real domain one function gives the engine's "now", and `status` shows a clock hold | [docs/authoring.md](authoring.md), [docs/blocks/engine-loop.md](blocks/engine-loop.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-494 | Lowering refuses a job name that is not one directory component | [README.md](../README.md), [docs/authoring.md](authoring.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md), [docs/runner-design.md](runner-design.md) |
| DL-495 | A job's name is its subject without block comments | [README.md](../README.md), [docs/authoring.md](authoring.md), [docs/ir-design.md](ir-design.md), [docs/jil-statement-syntax.md](jil-statement-syntax.md) |
| DL-496 | `engine stop --wait` confirms the exit by the engine's process, not by its lock | [docs/access-model.md](access-model.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md) |
| DL-497 | The launch tests prove which shell runs and what it is handed, not each shell | [docs/deploy.md](deploy.md), [docs/runner-design.md](runner-design.md) |
| DL-498 | The control socket speaks one dialect, v5; v1 to v4 are refused by name | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/gateway.md](gateway.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-499 | The engine's own account states the person who acts, one request at a time | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/gateway.md](gateway.md), [docs/glossary.md](glossary.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-500 | Status-hook observations name catalog jobs only | [docs/runner-design.md](runner-design.md) |
| DL-501 | The terminal UI does not stop on a trace entry at or below its cursor |  |
| DL-502 | A spawn record the wrapper cannot build takes the path of one it cannot write | [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-503 | An exit the wrapper sees after the lifeline is lost belongs to the engine's loss | [docs/agents/coordination.md](agents/coordination.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-504 | A store with no journal record is an unfinished first start and is refused by name | [docs/deploy.md](deploy.md), [docs/runner-design.md](runner-design.md) |
| DL-505 | The audit of code and tests that rest on hand-built state is closed |  |
| DL-506 | A commit message is written for the reader of the log | [docs/agents/coordination.md](agents/coordination.md) |
| DL-507 | The web service takes a base path, and the person from the proxy's headers | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/deploy.md](deploy.md) |
| DL-508 | A review stamp is a local tag; the remote holds release tags and one archive tag |  |
| DL-509 | The web service is reached under more than one host name | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/deploy.md](deploy.md) |
| DL-510 | The UI of a web person shows that person in its header | [docs/deploy.md](deploy.md), [docs/runner-design.md](runner-design.md) |
| DL-511 | The jobs filter takes patterns, a status test, a box test and negation | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-512 | A click on a box's marker folds it, and the jobs table names the fold keys | [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-513 | A pull request merges by a fast-forward of its tested commit | [README.md](../README.md), [docs/agents/coordination.md](agents/coordination.md), [docs/agents/operating-model.md](agents/operating-model.md) |
| DL-514 | A person's regular expression in the UI is matched under a processor-time limit | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-515 | The merge train lands by a fast-forward push and runs a failed read again | [docs/agents/coordination.md](agents/coordination.md), [docs/agents/operating-model.md](agents/operating-model.md) |
| DL-516 | The event console lists its verbs and statuses in its help and completes them | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-517 | The guard lets the delete of a merged remote branch through without a question | [docs/agents/coordination.md](agents/coordination.md), [docs/agents/operating-model.md](agents/operating-model.md) |
| DL-518 | A key queued behind a key that changes what keys mean fires no verb | [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-519 | Tab in the console line completes also when the grey text is not showing | [docs/runner-design.md](runner-design.md) |
| DL-520 | Panes resize by dragging their border, and `+` and `-` resize the focused pane | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-521 | A reread stores its forecast only for the configuration revision still applied |  |
| DL-522 | An update is atomic across the jobs it names | [docs/operations.md](operations.md), [docs/runner-design.md](runner-design.md) |
| DL-523 | A process report takes effect in the turn it arrives | [docs/runner-design.md](runner-design.md) |
| DL-524 | An attempt that ends as its stop sequence finishes still gets its survivor reading |  |
| DL-525 | An update stops every process the engine owns for a job it names, whatever the row says | [docs/blocks/update.md](blocks/update.md), [docs/deploy.md](deploy.md), [docs/operations.md](operations.md) |
| DL-526 | A file watch an update holds or has stopped is not launched while the update waits | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/update.md](blocks/update.md), [docs/runner-design.md](runner-design.md) |
| DL-527 | While an update waits, no job it names is launched, unchanged box members included | [docs/blocks/update.md](blocks/update.md), [docs/operations.md](operations.md) |
| DL-528 | The job row's `held` field says nothing about a start that waits | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-529 | Release 2.0.0: the exports stay and the installed package is checked by hand | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md) |
| DL-530 | The linter says each thing once | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/ir-design.md](ir-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-531 | A hold release and a `status:` line, stated and pinned | [docs/autosys-semantics.md](autosys-semantics.md), [docs/operations.md](operations.md) |
| DL-532 | The terminal UI's selection is a job, not a row | [docs/cli-tui-qualification.md](cli-tui-qualification.md) |
| DL-533 | An edit of only a `status:` line is not a reason to stop a job | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-534 | `explain` answers why a job has not started | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-535 | The terminal UI shows why a job has not started and goes to each cause | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/runner-design.md](runner-design.md) |
| DL-536 | Transitions are committed with the journal record that produced them | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/gateway.md](gateway.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-537 | A run opens where the oracle starts it | [docs/control-protocol.md](control-protocol.md), [docs/ir-design.md](ir-design.md), [docs/runner-design.md](runner-design.md) |
| DL-538 | `scripts/refs.py` answers where a name is defined, referenced or called | [docs/agent-workflow.md](agent-workflow.md) |
| DL-539 | The engine commits an index of run openings and of records by job | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-540 | The `history` query answers a job's past runs in bounded pages | [README.md](../README.md), [docs/access-model.md](access-model.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-544 | The wrapper observes the command's exit before it reads the lifeline | [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-543 | Pruning takes one bounded step at a time; snapshot cleanup commits on its own | [docs/runner-design.md](runner-design.md) |
| DL-548 | `nav` answers a name it does not find with the names that contain it | [docs/nav.md](nav.md) |
| DL-549 | The offline run history reads a run under the rev in force at its opening | [docs/runner-design.md](runner-design.md) |
| DL-550 | Only the engine's own start entry plans a launch | [docs/glossary.md](glossary.md), [docs/runner-design.md](runner-design.md) |
| DL-541 | The terminal UI reads its history from the stored transitions | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-545 | An archive database keeps verified copies of what retention prunes | [README.md](../README.md), [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-551 | A decided start is wanted until its run ends | [docs/runner-design.md](runner-design.md) |
| DL-552 | A job's time limit is about twice its usual time, and the suite prints its slowest tests |  |
| DL-553 | A start writes no record before its history row is committed | [docs/runner-design.md](runner-design.md) |
| DL-554 | An event that comes from outside the engine is checked against a schema | [docs/control-protocol.md](control-protocol.md) |
| DL-555 | The offline run history reads the windows the store records | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-556 | A restart refuses an unknown `[engine]` key | [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-557 | The run root's files follow the store's retention | [README.md](../README.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-558 | Linux is the runtime; macOS is a development platform; EL7 is no target |  |
| DL-559 | An update never restarts a box; a box-membership change waits for quiet trees | [README.md](../README.md), [docs/authoring.md](authoring.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-560 | An update with nothing to stop commits its intent and its application in one transaction | [docs/blocks/update.md](blocks/update.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md) |
| DL-561 | `status:` takes SUCCESS, FAILURE and TERMINATED; IR-F moves to 0.4 | [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/ir-design.md](ir-design.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-562 | An update restarts no box at all; a stored intent that names box roots is refused | [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-563 | A failed engine says nothing more and leaves: one latch, set where the failure is first seen, that ends the loop, and two gates that read it | [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-564 | An update gives a changed member that still waits in its box's run one attempt | [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-565 | A draining engine launches no file watch an update takes up; the restart does | [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/update.md](blocks/update.md), [docs/runner-design.md](runner-design.md) |
| DL-566 | A file watch an update changed since its attempt's dispatch is replaced, not taken up | [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/fw-observation.md](blocks/fw-observation.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-567 | `reread` and `update` require the ops tier | [docs/access-model.md](access-model.md), [docs/architecture.md](architecture.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md) |
| DL-568 | Explore draws ELK routes by default and its controls are menus |  |
| DL-569 | `update` applies what `reread` read | [README.md](../README.md), [docs/architecture.md](architecture.md), [docs/blocks/update.md](blocks/update.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-570 | The terminal UI shows a pending read or update in a banner, and `u` reads the files | [README.md](../README.md), [docs/blocks/update.md](blocks/update.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/control-protocol.md](control-protocol.md), [docs/runner-design.md](runner-design.md) |
| DL-571 | The terminal UI reviews a read and applies it | [README.md](../README.md), [docs/blocks/update.md](blocks/update.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-572 | A read on the engine's loop that takes long is logged | [README.md](../README.md), [docs/deploy.md](deploy.md) |
| DL-573 | A `reread` does its checks and its difference once |  |
| DL-574 | The engine logs when its loop stalled | [README.md](../README.md), [docs/deploy.md](deploy.md) |
| DL-575 | One pipe to the wrapper; the wrapper signals its command and ends its group | [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-576 | A running attempt is stopped only through its wrapper | [docs/authoring.md](authoring.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/update.md](blocks/update.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-577 | `sendevent` takes `-E EVENT` and the vendor's JOB_ names of the flag events |  |
| DL-578 | `SET_GLOBAL NAME=DELETE` deletes the global |  |
| DL-579 | An update sets a global its estate newly declares | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-580 | An engine start ends what carries the run root's marker, then reads each spool once | [docs/architecture.md](architecture.md), [docs/authoring.md](authoring.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/update.md](blocks/update.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/incident-triage.md](incident-triage.md), [docs/integration-testing-inventory.md](integration-testing-inventory.md), [docs/runner-design.md](runner-design.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-581 | `dsl41 run` ends in two parts: the settle decides the exit code once, the leave cannot change it | [docs/access-model.md](access-model.md), [docs/agent-workflow.md](agent-workflow.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-582 | One reader for the wrapper's spool records: a bad time is dropped, a bad record refused | [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-583 | The terminal UI's read and update are out until their answer is shown |  |
| DL-584 | An append is prepare, commit, install: a record that fails the folds or the replay's and restart's readers the prepare runs is not committed | [docs/runner-design.md](runner-design.md) |
| DL-585 | A start reads its stored state before it activates anything; a value that does not read refuses it by name, and the offline readers name it and go on | [docs/blocks/capacity.md](blocks/capacity.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/incident-triage.md](incident-triage.md), [docs/runner-design.md](runner-design.md) |
| DL-586 | `engine.job_exec` composes a plain program as `exec`; SEND_SIGNAL signals that program | [docs/access-model.md](access-model.md), [docs/authoring.md](authoring.md), [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/attempts.md](blocks/attempts.md), [docs/blocks/wrapper.md](blocks/wrapper.md), [docs/control-protocol.md](control-protocol.md), [docs/deploy.md](deploy.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/wrapper-protocol.md](wrapper-protocol.md) |
| DL-587 | An owner, a designer and an operator replace the boss and the advisor; one review by another vendor answers each statement of a design file | [docs/agents/operating-model.md](agents/operating-model.md) |
| DL-588 | `scripts/peer.sh` refuses a call without `--effort`; the merge train's conflict message names the operator; the project client defaults follow the seats |  |
| DL-589 | A small item folds two steps: its designer's session may run it, and one reviewer reads the design and the code in one pass | [docs/agents/operating-model.md](agents/operating-model.md) |
| DL-590 | A job timer derives recurrence from a detached trigger | [README.md](../README.md), [docs/blocks/scheduler.md](blocks/scheduler.md), [docs/runner-design.md](runner-design.md) |
| DL-591 | Each job owns its pending occurrence and settled schedule boundary | [docs/autosys-semantics.md](autosys-semantics.md), [docs/blocks/policies.md](blocks/policies.md), [docs/blocks/scheduler.md](blocks/scheduler.md), [docs/blocks/update.md](blocks/update.md), [docs/control-protocol.md](control-protocol.md), [docs/glossary.md](glossary.md), [docs/incident-triage.md](incident-triage.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-592 | A named schedule refusal halts new starts until an operator clear | [docs/blocks/scheduler.md](blocks/scheduler.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-593 | Bind the first stop and the eventual outcome to the observed attempt | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/simulation-coverage.md](simulation-coverage.md) |
| DL-594 | Convert an eligible quiet v29 root to v30 under service exclusion |  |
| DL-595 | Run one offline root upgrade between the installation stop and start |  |
| DL-596 | Halt the owning job when its scheduled start decision faults | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-597 | Halt a job when applying its scheduled start fails | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-598 | Each job owns its start decision within a cascade | [docs/control-protocol.md](control-protocol.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-599 | Release an idle manual job or box without starting it | [docs/autosys-semantics.md](autosys-semantics.md), [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/operations.md](operations.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/simulation-coverage.md](simulation-coverage.md), [docs/state-machines.md](state-machines.md), [docs/statechart-engine.md](statechart-engine.md) |
| DL-600 | A clear of a queued job scans its queue | [docs/control-protocol.md](control-protocol.md), [docs/incident-triage.md](incident-triage.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-601 | A release converts the previous state's root at its own start | [README.md](../README.md), [docs/blocks/policies.md](blocks/policies.md), [docs/blocks/scheduler.md](blocks/scheduler.md), [docs/deploy.md](deploy.md), [docs/glossary.md](glossary.md), [docs/protocol-evolution.md](protocol-evolution.md), [docs/runner-design.md](runner-design.md) |
| DL-602 | The engine logs its lifecycle | [docs/deploy.md](deploy.md) |
| DL-603 | Protect the tested commit before the train runs and before it lands | [README.md](../README.md), [docs/agents/coordination.md](agents/coordination.md) |
| DL-604 | Copy selected text from a frozen log or event view | [README.md](../README.md), [docs/cli-tui-qualification.md](cli-tui-qualification.md) |
