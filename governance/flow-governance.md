---
title: Flow Governance (experimental)
doc_tier: governance
doc_category: live
status: current
implementation_status: implemented
source_of_truth: this file (flow-mode governance substance); process/flow-loop.md §4.3 owns the checkpoint trigger/action/resume semantics
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
supersedes: []
superseded_by: null
load_discipline: on-demand
size_target: 18KB
split_trigger: if any single section grows past 6KB, split it into a flow-governance extension doc
notes: >
  EXPERIMENTAL standalone governance charter for flow mode (the 4-role
  plan → plan-review → human plan signoff → deliver → QA/triage → human ship
  signoff chain, engine-kit/flow/). Deliberately OUTSIDE the constitution in
  v1: charter opt-in only, on-demand load, zero always-load footprint. Its
  normative force comes from the charter validator's mode dispatch, the flow
  engine's mechanical invariants, and the kernel inventory rows extracted from
  this file (engine-kit/tools/constraint-inventory/08-flow-governance.yaml).
---

# Flow Governance — the 4-role flow chain (EXPERIMENTAL)

> **STATUS: EXPERIMENTAL.** Flow mode runs ONLY where a mission charter opts in
> explicitly (`orchestration_mode: flow`, under the `orchestration_flow_mode`
> framework capability). A charter without that opt-in gets the delivery chain,
> byte-identically. This document is loaded on-demand; it is part of no
> cold-start always-load set.

## §1 Scope & status

Flow mode is a single-envelope alternative to the milestone/sub-sprint
delivery chain: one plan agent drafts a complete plan; an adversarial
plan-review agent (different harness + model) iterates it to PASS; a human
signs the plan; one deliver agent implements the entire signed plan; an
independent QA agent (different harness + model) verifies by execution across
bounded triage rounds; a human signs the ship. The runtime is
`engine-kit/flow/` — a standalone state machine that imports pure legacy
components and never routes through the legacy driver or campaign engines.

**Opt-in mechanics.** `orchestration_mode: flow` in the mission charter is the
ONLY entry into flow mode; the mode's absence (or `delivery`) selects the
legacy chain with zero behavior change, and an unknown mode value fails closed
to the strictest interpretation. The two chains never mix: a flow charter is
refused by every public legacy execution entrypoint, and the flow engine
refuses a non-flow charter (both at fresh start and at resume). Charter
`tooling` shape is mode-split — flow-only and legacy-only keys are mutually
exclusive, enforced by the schema discriminator and re-asserted semantically
by the charter validator.

**Relationship to the constitution.** Flow is an experimental ALTERNATIVE
chain, opted into explicitly per charter. The five-role chain
(research / deliver / dev / review / acceptance) remains the v4 constitution's
only universal chain; nothing in this document amends, weakens, or
reinterprets the constitution, and on any perceived conflict the constitution
governs — flow mode simply does not run without its explicit opt-in. Merging
this document into the constitution (as its §13) together with entry into the
constitution's §7.0 hard registry IS the v5-major promotion event under the
constitution's versioning contract; a migration guide ships at that time.
Until then, flow's normative force comes from this file, the charter
validator's mode dispatch, and the flow engine's runtime invariants — never
from silent edits to constitutional text.

## §2 The four roles & their surfaces

| Display name | Charter key | Internal role | Sandbox posture | Output contract |
|---|---|---|---|---|
| Flow Plan Agent | `tooling.plan` | `flow_plan` | `read_only` (pinned) | `flow-plan-verdict` |
| Flow Plan-Review Agent | `tooling.plan_review` | `flow_plan_review` | `read_only` (pinned) | `flow-plan-review-verdict` |
| Flow Deliver Agent (Implementer) | `tooling.deliver` | `flow_deliver` | `workspace_write` | `flow-deliver-verdict`; `flow-triage-verdict` in triage mode |
| Flow QA Agent | `tooling.qa` | `flow_qa` | `workspace_write` + post-hoc write gate | `flow-qa-verdict` |

- **Charter surface.** A flow charter routes exactly
  `tooling.{plan, plan_review, deliver, qa, eval}` — `eval` included, because
  the engine's deliver-side and triage-side eval gates run
  `tooling.eval.cmd`. Legacy-only tooling keys are validation errors in flow
  mode, and flow-only keys are errors in a delivery charter.
- **Pinned read-only roles.** `plan` and `plan_review` have their sandbox
  pinned to `read_only`; any other declared value is a validation ERROR. The
  ENGINE writes every flow artifact (the PLAN document, ledger, signoff,
  checkpoints, RESULTS) — read-only roles produce verdicts, not files.
- **Structured verdicts only.** Every flow role's output must validate against
  its verdict schema (`schemas/flow/`). A schema-invalid verdict is a hard
  gate failure at the consuming step; the engine never repairs, coerces, or
  partially accepts one.
- **Skill mounting.** The plan agent may request skills from the closed
  catalog only (cap 4), and requests are fail-closed: an unknown,
  charter-disabled, or role-incompatible id is rejected and recorded, never
  silently dropped. Judge/gate skills never mount on author roles, and NO
  grant ever mounts on `qa` or `plan_review` (judge independence). Accepted
  grants apply to later plan revisions and to deliver/triage, and they enter
  the per-role effective skill hashes that gate 1 freezes — a post-sign
  grant change goes stale, not silently live. (The author-mount denylist is
  curation-dependent; a Cluster-B tripwire test guards that the catalog's
  judge/gate skills stay covered by it.)
- **Distinct-naming rule.** The flow implementer is always written
  "Flow Deliver (Implementer)" wherever confusion is possible: it WRITES CODE.
  The delivery chain's Deliver role ("Delivery-Loop Deliver (Tech Lead)")
  plans, orchestrates, and closes but does not implement. Prose, prompts, and
  role cards must qualify which Deliver they mean; an unqualified "Deliver" in
  a flow context is a doc bug.

## §3 Flow gates — two human gates, and spawn legitimacy

**Gate 1 — plan signoff (human; blocking rc10).** When plan review passes
(the ENGINE-derived open blocking count is 0), the flow pauses. The human
signs with `--sign-plan`, which freezes a base signoff digest over
`{flow_id, PLAN document sha256, requirement snapshot sha256, charter hash,
per-role effective skill hashes}`. Nothing implementation-side happens before
this gate. After signing, EVERY post-sign spawn, every eval-gate run, and
every terminal transition first re-derives the digest from the live inputs
and compares: any drift means the signoff is STALE and the flow fails closed
into the `plan_signoff` checkpoint — a stale signoff never advances anything.
Post-sign authority changes (allowlist extension, scope extension, skill
grants) happen ONLY as human-signed deltas appended to an ordered chain: each
delta binds the previous digest, the effective authority is the chain head,
and appending a delta invalidates any ship decision authored against the old
head.

**Gate 2 — ship signoff (human; blocking rc10).** When a QA round ends with
the engine-derived open blocking count at 0, the engine writes the ship
summary (RESULTS.md: regression matrix, round arithmetic, environmental
failures, diff summary) and pauses. Flow NEVER auto-ships in v1: only the
human's `--sign-ship` decision ends the flow in `done`, and `no_ship` halts
with a recorded rationale. The ship decision binds FIVE live values — the
effective signoff digest (delta-chain head), `final_head{oid, ref}`, the PLAN
sha, the ledger digest, and the RESULTS sha — and ingestion re-verifies all
five against live state. Signing additionally requires the worktree to be
clean except QA-allowlisted evidence artifacts and RESULTS.md itself: an
uncommitted tracked edit is invisible to all five bindings, so its presence
refuses the signing act until the human commits or reverts it.

**Spawn legitimacy.** Only the flow engine spawns flow roles, and only from
its own state machine. The plan agent must not spawn its own reviewer; the
deliver and plan agents must not spawn QA. A "verdict" produced anywhere
other than the engine-dispatched spawn for the current state is INVALID: the
engine consumes only the structured output of the spawn it dispatched, so an
improperly sourced verdict has no ingestion path — and a human must not
launder one in through a checkpoint decision either. Self-arranged review or
QA is not independence; it is the anti-pattern §7 names first.

## §4 Role-boundary invariants (hard within flow mode)

These invariants are hard rules inside flow mode. They are phrased
independently here; the delivery chain's role boundaries live in the
constitution and are neither cited nor altered by this section.

**§4 F#1 — fresh sessions, self-contained prompts, repo-only transfer.**
Every spawn is a fresh adapter session driven by an engine-projected,
self-contained prompt (the projections are pure functions of engine-passed
state — no clock, no filesystem reads, no hidden channel). Information moves
between roles ONLY through repository artifacts: the requirement snapshot,
the signed PLAN, the round ledger, verdicts, and checkpoint documents. There
is no chat backchannel between flow roles.

**§4 F#2 — plan review is a read-only, independent judge of the plan.**
The plan reviewer's effective harness AND model must both differ from the
plan agent's, and both sides must be declared — an unprovable independence
claim is a validation ERROR, not a warning. The reviewer judges the plan
document against the requirement snapshot and prior rounds, in the strict
findings grammar with stable finding ids (schema-enforced), and must not
re-raise a finding recorded as resolved unless it presents new evidence.

**§4 F#3 — deliver acts only inside the signed envelope.** No implementation
before gate 1; the deliver handler's first act is the signoff freshness
assertion. The signed PLAN is the ONLY scope envelope. Mechanical
enforcement, as built:

- The engine's PLAN audit commit pins the exact materialized file manifest
  (`state.plan_doc.files`, path → sha256 recorded at materialization): the
  workspace must be clean except exactly that manifest, every committed file
  is re-verified byte-exact, the commit goes through an isolated index, and
  the commit's changed-path set must equal the manifest — all before any
  deliver baseline is recorded.
- The scope guard mechanically checks the FULL change set — the committed
  range plus staged/unstaged/untracked worktree state, renames enumerated on
  both sides, symlink and submodule/gitlink changes treated as automatic
  violations — against the plan's `do_not_touch` globs plus the protected
  surfaces. It runs on the first deliver AND on every triage round, over both
  the per-operation delta and the cumulative delta since the signed plan.
- A baseline re-epoch (a newly committed plan version after re-scope/re-sign)
  is admitted ONLY after the pre-epoch delta `old_baseline..HEAD` passes the
  scope gate under the live envelope — commits left behind by a failed or
  interrupted operation can never be silently exempted by re-scoping.
- Protected surfaces are NEVER epoch-relative: they bind absolutely,
  regardless of where any baseline moves.

Violations fire BEFORE the eval gate and before any QA round, CLASSIFIED by
tier: a charter-scope hit (`do_not_touch`, or the symlink/gitlink
conservatism) fires the `scope_deviation` checkpoint; a protected-BASELINE
hit — any touch of the quickfix mandatory surfaces or the flow artifact
surfaces — fires `forbidden_list_redline` instead, whose only remedies are
revert and abort (no extension path exists there). On mixed hits the redline
checkpoint wins (strictest).

**§4 F#4 — QA is independent, write-confined, and execution-grounded.**
The QA agent's effective harness AND model must both differ from the deliver
agent's (validation ERROR on sameness or unprovability — no warning tier).
QA may write ONLY inside the charter `tooling.qa.write_allowlist` plus the
engine-owned per-round report directory. Enforcement is per-round, as built:

- Each round records a baseline: a clean workspace fingerprint, with ONE
  deliberate exemption — uncommitted paths inside the effective QA allowlist
  (they are QA's legitimately-uncommitted evidence; an all-rejected triage
  changes nothing, so demanding full cleanliness would wedge every round
  after the first QA write). Untracked exempt artifacts are inventoried
  (path → content sha) so a later revert to this baseline is reproducible.
- HEAD equality against the round baseline — `head_oid` AND `symbolic_ref` —
  is asserted BEFORE the QA spawn and AGAIN after it, before the verdict is
  consumed. Backward reset, rewritten history, a detached HEAD, and a
  same-OID branch switch are all refused.
- The post-round write gate covers staged, unstaged, untracked, rename,
  symlink, gitlink, and unexpected-commit changes, fail-closed, against the
  allowlist + report dir with the protected surfaces (framework policy ∪ flow
  artifacts ∪ charter `qa.do_not_touch`) excluded from any allowance.
- A violating round's verdict is QUARANTINED under a workspace-epoch stamp:
  after ANY workspace movement the stamp no longer matches and re-consumption
  is refused. Release happens only through the explicit human decision —
  revert (the executor honors the exempt-artifact inventory) or a signed
  `extend_allowlist` delta after which the guard re-runs clean. The engine
  never reverts silently.

QA never edits functional code — findings only, each with a mandatory
executed repro — and reports only what it actually verified, including
investigated false positives.

**§4 F#5 — deliver owns triage; disagreement escalates, never overwrites.**
The deliver agent (triage mode) is the ONLY author of finding dispositions.
Every open blocking finding must receive a disposition (a missing one, or one
naming an unknown finding id, is a gate failure). A rejection REQUIRES a
written rationale, schema-enforced and recorded in the ledger. If QA's next
round re-raises a rejected finding, its status becomes contested and the
`qa_triage_deadlock` checkpoint escalates to per-finding human arbitration.
Triage can never overwrite the human-owned `contested`/`resolved` statuses,
and the deliver agent must not modify QA-authored reports or evidence — the
flow artifact surfaces are protected against it mechanically.

**§4 F#6 — boundaries inherit transitively.** Any helper, sub-agent, script,
or tool a flow role engages operates under that role's full boundary set. A
role must not obtain indirectly what these invariants deny it directly, and
delegation never launders a prohibition.

## §5 The nine flow MANDATORY_CHECKPOINTS

Canonical ids with one-line triggers; the full trigger/action/resume
semantics live in `process/flow-loop.md` §4.3 (the single canonical home) and
the machine mirror is the validator's flow checkpoint tuple + the
`flow-checkpoint-decision` schema.

1. `mission_start` — flow charter accepted + requirement snapshot recorded,
   before the first spawn of any role.
2. `plan_review_nonconvergence` — the review-round threshold is reached
   without PASS, the same P0 survives 3 consecutive rounds, or dry-stop
   while still failing.
3. `plan_signoff` — plan review passes; human gate 1 (rc10).
4. `scope_deviation` — the mechanical scope guard hits, or a role
   self-reports an out-of-envelope change.
5. `forbidden_list_redline` — the deliver/triage scope gate classifies a
   protected-BASELINE (Tier-0) hit; redline wins on mixed hits, and its only
   remedies are revert and abort. QA-side Tier-0 writes surface through the
   allowlist gate as `qa_allowlist_violation` (quarantine + revert) instead.
6. `deliver_gate_hard_fail` — the eval gate fails after its one bounded
   retry, or any flow spawn hard-faults (adapter error / schema-invalid
   verdict / pre-spawn fingerprint refusal).
7. `qa_triage_deadlock` — a rejected finding is re-raised (contested), or
   the QA loop dry-stops with open blocking findings.
8. `qa_round_cap_exceeded` — the explicit round-cap boundary: cap reached
   with open blocking findings (a clean final round ships instead).
9. `flow_ship_signoff` — open blocking count 0; human gate 2 (rc10).

**Non-bypass.** A flow charter must declare all nine. The validator refuses
to boot a charter that omits, empties, disables, or semantically overrides
any of them — the same four bypass shapes the delivery chain forbids, checked
against the flow tuple. Engine-runtime checkpoints (`inflight_recovery`,
`qa_allowlist_violation`, `budget_exceeded`) are engine-fired, not
charter-declared; `budget_exceeded` is not decision-resumable in v1 (§8).

**Decision ingestion.** Every human resolution travels as ONE digest-bound
`flow-checkpoint-decision` file and is ingested three-phase
(validated → applied → consumed) with kind-specific validators running
BEFORE journaling; a digest mismatch or an already-consumed decision is
refused, never replayed. Mandatory checkpoints fire when their triggers
occur — the triggers are executable engine code, never dangling prose.

## §6 Severity rubric (canonical home for flow)

The severity rubric below is the canonical wording for ALL flow judging —
plan review and QA share it verbatim, every round. The engine's prompt
projection (`engine-kit/flow/prompts.py::severity_rubric_block`) mirrors
these three lines exactly; a drift-guard test pins doc-vs-prompt equality.

- P0 — data error / security hole / contract break / feature unusable.
- P1 — clear behavioral defect, or output that misleads its users.
- P2 — improvement; listed separately, NEVER mixed into P0/P1.

**Blocking arithmetic.** Blocking = OPEN P0 + P1 only. P2 items are listed in
their own section, never block, and never enter blocking counts. The ENGINE
derives the authoritative blocking count from the findings list and the
ledger's open statuses; a verdict whose self-reported count disagrees with
the derived value is a gate failure. Loop advancement and convergence
decisions consume only the derived value.

## §7 Flow anti-patterns

Each of these is a violation of this charter, not a style preference:

1. **Spawning QA (or plan review) from an author session.** A deliver or plan
   session arranging its own judge produces an invalid verdict (§3 spawn
   legitimacy).
2. **Implementing before plan signoff.** Any workspace mutation ahead of
   gate 1 is out-of-envelope by definition (§4 F#3).
3. **Deliver editing QA-authored content.** Reports, evidence, and verdicts
   belong to QA; triage answers findings in the ledger, never by rewriting
   them (§4 F#5).
4. **QA "verifying" by inspection.** Reading code is not verification; every
   finding carries an executed repro, and a finding without one is
   schema-invalid (§4 F#4).
5. **Mixing P2 into blocking arithmetic.** P2 never blocks; inflating (or
   laundering) counts is caught by engine-side derivation (§6).
6. **Rejecting findings without written rationale.** A bare rejection is
   schema-invalid; the rationale enters the ledger and faces the next QA
   round (§4 F#5).
7. **Extending the allowlist or scope without a signed delta.** Authority
   changes only through the checkpoint-decision path that appends to the
   signoff chain; any other widening is a violation (§3 gate 1).

## §8 Known blind spots (honest limits)

v1 flow enforcement is strong where it is mechanical and honest where it is
not. Adopters and reviewers should know exactly where the walls are:

- **`.gitignore` blind spot.** Ignored paths are not enumerated by the write
  and scope guards (same limit as the quickfix lane). Mitigation is static:
  the validator requires a non-empty QA allowlist (no match-everything
  globs), requires `tooling.qa.do_not_touch` as the charter's DECLARED
  functional surface, and refuses any allowlist/functional-surface
  intersection; QA artifacts belong in the engine report directory. The
  static layer is exact over the declared surfaces and containment-sound
  over the framework's any-depth policy globs; the per-round runtime guard
  covers the actually-touched paths.
- **Shared worktree (v1 trade-off).** QA runs in the deliver worktree, not an
  isolated one. Cross-contamination risk is covered in depth — different
  harness + model, the per-round allowlist gate, the double HEAD-equality
  assertion, and the human ship gate — and worktree isolation is the named
  v2 upgrade.
- **Clean-tree exemption for QA artifacts.** Round baselines and ship signing
  tolerate uncommitted QA-allowlisted artifacts (an all-rejected triage
  changes nothing, so full cleanliness would wedge every later round). The
  fingerprint still hashes the full workspace, and untracked exempt
  artifacts are inventoried path → sha so reverts stay reproducible.
- **Forward-commit routing.** A QA commit whose changed paths all sit inside
  the allowlist is still a violation (QA never commits) — but it routes as
  quarantine + the revert remedy through the allowlist checkpoint, not as an
  unresumable hard fail. Reset, amend, detach, and branch switches remain
  hard fails.
- **`budget_exceeded` is terminal in v1.** No decision reopens a
  budget-halted flow, and a charter edit cannot either (resume fail-closes on
  charter drift). The work restarts as a fresh flow under a larger budget; a
  signed budget-raise channel is an explicit v2 follow-up.
- **`extend_scope` is not yet ingestible.** The decision schema binds an
  `extend_scope` action at `scope_deviation`, but v1 registers no applier for
  it — the engine refuses such a decision fail-closed before journaling, and
  checkpoint bodies do not advertise it. Widening the envelope in v1 means
  revert, or abort and re-plan; an ingestible scope-amendment signoff delta
  is a v2 follow-up.
- **Eval-collection residual.** The engine cannot prove what
  `tooling.eval.cmd` reads. A charter's eval command must not collect
  QA-allowlisted directories into the gate, or QA-written files could
  influence an eval verdict; this is charter-authoring guidance (carried as
  an operator note in `process/flow-loop.md`), not a mechanical wall.
- **Prose-level scope deviation is not fully mechanical.** The guards catch
  path-level violations; a deliver that drifts from the plan's intent while
  touching only allowed paths is caught by QA judging against the plan and
  by the human's diff review at the ship gate.
- **`read_only` is permission-level.** The pinned read-only sandbox for
  plan/plan-review is harness permission enforcement, not an OS boundary —
  defense in depth. The hard guarantee is that the ENGINE writes all flow
  artifacts, so a misbehaving read-only role cannot author authority.
