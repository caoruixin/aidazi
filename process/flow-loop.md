---
title: Flow Loop (experimental)
doc_tier: process
doc_category: live
status: current
implementation_status: implemented
source_of_truth: this file (flow loop process + checkpoint semantics §4.3); governance/flow-governance.md (governance substance)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
supersedes: []
superseded_by: null
load_discipline: on-demand
size_target: 36KB
split_trigger: if any section other than §4.3 grows past 8KB, split that section into a flow-loop extension doc; §4.3 (the canonical checkpoint contract, ~12KB) stays whole — splitting the contract would fragment its single canonical home. (PLAN §5.4 estimated ~20-24KB before §4.3 grew to its canonical size in G1; 36KB is the honest post-G3 budget.)
notes: >
  The normative process doc for flow mode — the experimental 4-role chain
  (plan → plan-review → HUMAN plan signoff → deliver → qa/triage loop → HUMAN
  ship signoff) driven by engine-kit/flow/. §4.3 is the single canonical home
  of the flow MANDATORY_CHECKPOINT trigger/action/resume contract. This doc
  does not restate process/delivery-loop.md (the legacy chain's process);
  governance substance (roles/surfaces, gates, F#1-F#6, rubric, anti-patterns,
  honest limits) lives in governance/flow-governance.md. On the control-plane
  forbid list: never default-loaded by a control-plane session.
---

# Flow Loop (experimental — charter opt-in via `orchestration_mode: flow`)

## §1 Scope & naming

Flow mode is the charter-explicit opt-in single-envelope chain: one plan agent
drafts a complete plan, an adversarial reviewer iterates it to PASS, a human
signs it, ONE deliver session implements the whole signed plan, an independent
QA agent verifies by execution across bounded triage rounds, and a human signs
the ship. The runtime is `engine-kit/flow/` (CLI: `engine-kit/flow/cli.py`,
shim `engine-kit/scheduling/flow_run.py`); exit codes are `0` done / `1`
error / `2` invalid / `10` paused-at-checkpoint / `11` ended-by-human.

**Relationship to the delivery loop.** This document does NOT restate
`process/delivery-loop.md`: the milestone/sub-sprint delivery chain remains
the constitution's only universal chain, and nothing here applies to it. A
charter without `orchestration_mode: flow` never enters this loop (every
public legacy entrypoint refuses a flow charter, and the flow engine refuses a
non-flow charter — both directions fail closed). Governance substance —
role-boundary invariants F#1-F#6, the two human gates, the severity rubric,
anti-patterns, honest limits — is canonical in
`governance/flow-governance.md`; this file owns the PROCESS: states, loops,
gates' operational order, and the checkpoint contract (§4.3).

**Naming discipline** (flow-governance §2): the flow implementer is always
"Flow Deliver Agent (Implementer)" where confusion is possible — it WRITES
CODE, unlike the delivery chain's Deliver (Tech Lead). An unqualified
"Deliver" in a flow context is a doc bug.

## §2 Roles → role cards

| Display name | Charter key | Internal role | Role card |
|---|---|---|---|
| Flow Plan Agent | `tooling.plan` | `flow_plan` | `role-cards/flow/plan-agent.md` |
| Flow Plan-Review Agent | `tooling.plan_review` | `flow_plan_review` | `role-cards/flow/plan-review-agent.md` |
| Flow Deliver Agent (Implementer) | `tooling.deliver` | `flow_deliver` | `role-cards/flow/flow-deliver-agent.md` |
| Flow QA Agent | `tooling.qa` | `flow_qa` | `role-cards/flow/qa-agent.md` |

`tooling.eval` is the fifth required charter key — not a role but the
deterministic eval gate the ENGINE runs after deliver and after every triage
fix. Triage rides the deliver adapter (same charter key, its own verdict
schema). plan/plan_review sandboxes are PINNED read_only; skill defaults live
in `skills/registry.yaml` `role_defaults` under the internal role keys.

## §3 Artifacts & authorship boundaries

The ENGINE writes every flow artifact; the two mutating roles write exactly
their own surfaces. Run home: `<repo>/.orchestrator/flow/<flow_id>/`.

| Artifact | Path | Author |
|---|---|---|
| Requirement snapshot | `<run>/requirement.snapshot.md` (+ sha in state) | engine, fresh start only — the running authority |
| Flow state | `<run>/state.json` (atomic tmp+replace) | engine |
| PLAN document + history | `docs/plans/<flow_id>/PLAN.md` + `PLAN.vN.md` | engine (materialized from the plan verdict) |
| Round ledger | `<run>/round-ledger.json` | engine (dispositions + arbitration mutate statuses) |
| Plan signoff + delta chain | `<run>/signoff/` | engine, on HUMAN `--sign-plan` / signed deltas |
| Checkpoints + decisions | `<run>/checkpoints/` (→ `consumed/`) | engine writes checkpoints; the HUMAN authors decisions |
| Transcripts + audit chain | `<run>/transcripts/`, `<run>/audit/flow-<id>.jsonl` | engine (hash-chained) |
| Eval evidence | `<run>/eval/runs/<label>/` | engine |
| QA report dirs | `<run>/rounds/qa/round-NN/` | Flow QA Agent (its always-writable surface) |
| RESULTS.md ship summary | `docs/plans/<flow_id>/RESULTS.md` | engine (deterministically regenerated) |
| Delivered code + fix commits | the repo, inside the signed envelope | Flow Deliver Agent (Implementer) — the only functional-code writer |

The flow artifact surfaces (PLAN doc, `docs/plans/`, the run-home state /
ledger / signoff / checkpoint files) are PROTECTED against both mutating
roles: a deliver/triage touch is a Tier-0 redline (§4.3 #5), a QA touch is an
allowlist violation (quarantine). Adopters should gitignore
`.orchestrator/` — the run home is machine-owned evidence, not deliverable
content.

## §4 State machine

### §4.1 The 10 states & transitions (as built)

```
idle → plan_pending ↔ plan_review_pending → plan_signoff_pending (HUMAN, rc10)
     → deliver_pending → qa_pending ↔ triage_fix_pending
     → ship_signoff_pending (HUMAN, rc10) → done
any state --budget / cap / contested / hard-fail / abort--> halted
```

`idle → plan_pending` fires `mission_start` first (§4.3 #1). Every transition
persists `state.json` atomically; every spawn is preceded by an `InFlightOp`
record carrying the R3 P0-2 workspace fingerprint (`head_oid` +
`symbolic_ref` + index/tracked/untracked content-hashes). On resume, an
unclosed InFlightOp re-spawns read-only roles (plan / plan_review) directly;
for MUTATING roles (deliver / triage / qa) the fingerprint is recomputed and
ANY component mismatch pauses at `inflight_recovery` with the diff presented.
Resume also refuses a non-flow charter, ANY charter content drift, and an
audit-chain-head mismatch — all fail-closed. The injected-clock wall-clock
budget is checked before dispatching any state handler (`budget_exceeded`,
§4.3 engine-runtime).

### §4.2 As-built honest behaviors (deliberate, precisely stated)

- **Forward-commit routing (QA).** A QA-round commit whose changed paths all
  sit inside the effective allowlist is STILL a violation (QA never commits)
  — but it routes as verdict quarantine + the revert remedy through
  `qa_allowlist_violation`, not as an unresumable hard fail. Backward reset,
  amend/rewritten history, a detached HEAD, and a same-OID branch switch
  remain hard fails (the round's HEAD-equality assertions, §8).
- **Clean-tree QA-artifact exemption.** QA round baselines and ship signing
  tolerate uncommitted QA-allowlisted artifacts (an all-rejected triage
  changes nothing, so demanding full cleanliness would wedge every round
  after the first QA write). The fingerprint still hashes the full
  workspace, and untracked exempt artifacts are inventoried path → sha so a
  later revert is reproducible.
- **`budget_exceeded` is terminal in v1.** No decision reopens a
  budget-halted flow; raising the budget in the charter does not either
  (resume fail-closes on any charter drift). Restart as a fresh flow under a
  larger budget; a signed budget-raise channel is an explicit v2 follow-up.
- **Post-sign charter edits are TERMINAL in v1.** Resume refuses ANY charter
  content drift outright at preflight — a mid-run charter edit would
  silently change routing/authority, and v1 has no authorized
  charter-amendment channel. This is DIFFERENT from PLAN / requirement /
  skill-grant drift, which fails closed into the `plan_signoff` checkpoint
  with a re-sign route (§6): a charter edit never reaches that gate — there
  is NO re-signable recovery, the flow restarts fresh. A signed
  charter-amendment channel (delta-chain style, like the allowlist deltas)
  is the explicit v2 design follow-up.
- **Eval byproducts are engine-attributed, never agent-attributed.** The
  engine snapshots the workspace before every eval-gate run and diffs after:
  NEW untracked paths the eval command left in the repo (e.g. python
  `__pycache__`) are auto-cleaned with an `eval_byproducts_cleaned` audit
  event; a TRACKED path the eval command modified is not losslessly
  cleanable and hard-fails with honest attribution (fix the eval cmd — write
  to `$EVAL_RUN_DIR` only; for python, prefix `PYTHONDONTWRITEBYTECODE=1`).
  Charter authoring advice: gitignore `__pycache__/` in the target repo.
- **Eval-gate timeout semantics (canonical wording — two DELIBERATE deltas
  vs the legacy driver's `_run_eval_cmd`).** (1) An eval-command TIMEOUT is
  an ordinary eval FAILURE inside the single-retry envelope — the legacy
  driver hard-fails immediately on timeout; flow gives the one bounded
  retry the same way as any non-zero exit. (2) An absent or malformed
  charter `tooling.eval.timeout_seconds` gets the bounded default (3600 s)
  — the legacy driver runs unbounded when no timeout is configured; a flow
  eval gate is NEVER unbounded.
- **`extend_scope` is schema-bound but NOT ingestible in v1** (§4.3 #4;
  flow-governance §8): no applier is registered, the engine refuses it
  fail-closed before journaling, and checkpoint bodies do not advertise it.
  v1 widening = revert, or abort + re-plan.
- **Redline classification (as wired).** The scope gates CLASSIFY hits:
  protected-BASELINE hits (quickfix `mandatory_surfaces` ∪ the flow artifact
  surfaces) fire `forbidden_list_redline`; charter-scope hits
  (`do_not_touch`, symlink/gitlink conservatism) fire `scope_deviation`;
  mixed hits take the redline (strictest). QA-side Tier-0 writes surface
  through the allowlist gate as `qa_allowlist_violation` instead —
  deliberate v1 routing; the write is never accepted on either route.

## §4.3 Flow MANDATORY_CHECKPOINTS — canonical trigger / action / resume semantics

This section is the **single canonical home** for the flow checkpoint contract
(PLAN §5.2). The machine mirror is
`engine-kit/validators/charter_validator.py::FLOW_MANDATORY_CHECKPOINTS` (the 9
charter-level ids) and `schemas/flow/flow-checkpoint-decision.schema.json` (the
per-checkpoint action payloads — the schema's checkpoint→action bindings MUST
match the tables below; a drift is a bug in whichever side moved without review).

Non-bypass discipline is identical to the delivery chain (Constitution §1.7-D):
none of the 9 may be **omitted / emptied / disabled / overridden** in a charter —
`charter_validator` rejects all four shapes against the flow tuple. Checkpoints
marked *(engine-runtime)* are fired by the engine and are NOT charter-declared.

### Decision ingestion protocol (applies to every checkpoint below)

Every human resolution is authored as ONE `flow-checkpoint-decision` file
(`schemas/flow/flow-checkpoint-decision.schema.json`) and ingested via the flow
CLI `--decision <file>`; `plan_signoff` and `flow_ship_signoff` are produced by
`--sign-plan` / `--sign-ship` (the ship decision is the `ship` action variant of
the same schema — there is no separate ship schema). Ingestion is three-phase and
crash-safe (DecisionJournal, PLAN §4.4):

1. **validated** — flow_id + checkpoint_id + the checkpoint INSTANCE digest all
   match the live pause and the decision digest verifies; the full decision
   content is journaled + audited. A mismatched/duplicate decision is refused,
   never replayed.
2. **applied** — the state transition and the decision take effect in the SAME
   atomic state persist. External effects (git revert, allowlist authority
   change, rescope) each get an **effect-journal entry** (payload + pre/post
   workspace fingerprint + idempotency key): intent recorded → effect executed →
   post fingerprint verified → transition committed. Resume reconciles half-done
   effects (not-done → redo; done → skip; half-done → `inflight_recovery`).
3. **consumed** — the decision file moves to `checkpoints/consumed/` (cleanup
   only; idempotently redoable after a crash).

Authority-changing actions (`extend_allowlist`, `extend_scope`) append a signed
**delta** to the plan-signoff chain; the effective signoff digest becomes the new
chain head, which **invalidates any previously authored ship decision** (it binds
the old head — PLAN §4.4 签署 delta 链).

Workspace fingerprints everywhere in this section are the R3 P0-2 tuple:
`head_oid` + `symbolic_ref` + index/tracked/untracked content-hashes. A detached
HEAD or a same-OID branch switch NEVER satisfies a fingerprint assertion.

### The 9 flow MANDATORY_CHECKPOINTS

#### 1. `mission_start`
- **Trigger**: a flow charter is accepted AND the requirement document snapshot
  (`requirement.snapshot.md` + sha256 recorded in flow-state) is ready, BEFORE
  the first spawn of any role. The trigger is executable, never dangling (R2
  P1-6): the engine fires it as the `idle → plan_pending` precondition.
- **Actions**: `proceed` (start the flow) · `abort` (rationale required).
- **Resume**: `proceed` → transition to `plan_pending` and dispatch the first
  plan spawn. `abort` → `halted` (terminal; rationale recorded).

#### 2. `plan_review_nonconvergence`
- **Trigger**: the plan↔plan-review loop reaches the review-round threshold
  (`tooling.plan_review.nonconvergence_review_threshold`, default 8) without a
  PASS, OR the same P0 finding id survives 3 consecutive review rounds, OR
  dry-stop (2 rounds with no new finding while still FAIL → contested).
- **Actions**: `rearm` (grant `additional_reviews` ≥ 1 more rounds) ·
  `re_scope` (rationale required — back to plan with a human scope correction) ·
  `abort`.
- **Resume**: `rearm` → `plan_review_pending` with the round budget extended.
  `re_scope` → `plan_pending` (the rationale is projected into the next plan
  spawn). `abort` → `halted`.

#### 3. `plan_signoff`
- **Trigger**: plan-review returns PASS (engine-derived blocking count is 0);
  the flow enters `plan_signoff_pending` and exits rc10 (blocking).
- **Actions**: signing itself is NOT a decision file — the human runs
  `--sign-plan`, producing the `flow-plan-signoff` document (base digest over
  {flow_id, plan sha, requirement-snapshot sha, charter hash, per-role effective
  skill hashes}). A decision file at this gate can only `abort`.
- **Resume**: `--resume` after signing re-verifies signoff freshness
  (`_assert_signoff_fresh`) and transitions to `deliver_pending`. The engine
  makes its isolated audit commit of the PLAN doc (clean-except-PLAN asserted)
  BEFORE recording the pre-deliver baseline (R2 P1-1 / R3 P0-5).

#### 4. `scope_deviation`
- **Trigger**: the mechanical scope guard finds the deliver/triage diff
  (pre-deliver..HEAD, incl. renames/submodules/untracked; per-operation delta AND
  the cumulative delta vs the signed plan on every triage round — R2 P0-3)
  touching the CHARTER-SCOPE envelope — `do_not_touch` globs, or the
  symlink/gitlink conservatism — OR a role self-reports an out-of-envelope
  change. Protected-BASELINE hits route to #5 `forbidden_list_redline` instead
  (mixed hits: redline wins). Fires BEFORE the eval gate and before any QA
  round.
- **Actions**: `revert_and_resume` (target fingerprint required; effect-journaled
  revert) · `abort` · `extend_scope` (scope_delta + rationale; appends a signoff
  delta) — **schema-bound but NOT ingestible in v1**: no applier is registered,
  the engine refuses it fail-closed before journaling, and checkpoint bodies do
  not advertise it (v1 widening = revert, or abort + re-plan).
- **Resume**: `revert_and_resume` → back to the state that dispatched the
  violating operation, workspace at the target fingerprint. `extend_scope`
  (v2, once its applier lands) → re-run the scope guard under the amended
  envelope, then continue the normal transition (eval gate → QA). `abort` →
  `halted`.

#### 5. `forbidden_list_redline`
- **Trigger**: the deliver/triage mechanical scope gate CLASSIFIES its hits
  (`flow.scope_guard.redline_hits`): any protected-BASELINE hit — the quickfix
  policy `mandatory_surfaces` ∪ the flow artifact surfaces (the
  `load_flow_protected` set) — fires THIS checkpoint instead of
  `scope_deviation`; on mixed hits redline wins (strictest). The trigger is
  executable (R2 P1-6) at exactly those gates: the first deliver, the
  pre-epoch re-baseline, and every triage round (per-operation + cumulative
  deltas). QA-side writes touching Tier-0 surfaces surface through the
  per-round allowlist gate and route as `qa_allowlist_violation` (verdict
  quarantined + the revert remedy) — deliberate, precisely-stated v1 routing:
  the write is never accepted on either route.
- **Actions**: `revert_and_resume` (target fingerprint required) · `abort`.
- **Resume**: `revert_and_resume` → workspace restored, the flow re-enters the
  state that produced the violation with the violation recorded in the ledger.
  `abort` → `halted`. There is NO acceptance path for a Tier-0 touch — no
  extend/re-scope action exists at this checkpoint.

#### 6. `deliver_gate_hard_fail`
- **Trigger**: the engine-run eval gate (`tooling.eval.cmd`) fails after the
  single permitted re-spawn (`eval_retry_used`) — at first deliver OR at any
  post-triage eval gate; also an AdapterError / schema-invalid verdict (or a
  pre-spawn fingerprint refusal) from ANY flow-role spawn — plan / plan_review
  / deliver / qa / triage. The closed checkpoint enum has no per-role
  hard-fail variant, so every spawn hard-fault fires THIS checkpoint with the
  failing role and state recorded in the checkpoint context; `retry` re-enters
  the state that failed.
- **Actions**: `retry` (one more human-authorized attempt, e.g. after an
  environment fix) · `re_scope` (rationale) · `abort`.
- **Resume**: `retry` → re-enter `deliver_pending` (or `triage_fix_pending`)
  with the retry recorded; the eval-retry budget is reset ONLY by this explicit
  human grant. `re_scope` → `plan_pending`. `abort` → `halted`.
- **Operator note (charter authoring)**: `tooling.eval.cmd` must not collect
  or depend on the QA allowlist directories — QA-written files must never be
  able to influence an eval verdict (flow-governance §8, eval-collection
  residual; the engine cannot prove what the eval command reads). It should
  also not write byproducts into the repo (`PYTHONDONTWRITEBYTECODE=1` /
  gitignore `__pycache__/` — §4.2 eval-byproduct attribution).

#### 7. `qa_triage_deadlock`
- **Trigger**: QA's next round re-raises (contests) a finding the deliverer
  rejected in triage — the finding's ledger status moves to `contested`; also
  the QA loop's dry-stop with open blocking findings.
- **Actions**: `arbitrate` (per contested finding id: `fix_required` |
  `rejection_upheld`, each with rationale) · `abort`.
- **Resume**: `arbitrate` → ledger statuses updated (`fix_required` re-opens the
  finding for a triage round; `rejection_upheld` → `resolved`); the flow
  re-enters `triage_fix_pending` if any finding re-opened, else the normal QA
  advance decision re-runs. `abort` → `halted`.

#### 8. `qa_round_cap_exceeded`
- **Trigger**: EXPLICIT boundary decision (not loop_controller's `fix_round >
  max` idiom — R1 P1-1): `qa_round >= cap` (charter `tooling.qa.loop.max_rounds`,
  default 3) while open blocking findings remain. Round-3-clean advances to ship
  instead; round-3-FAIL fires this.
- **Actions**: `grant_rounds` (`additional_rounds` 1..3 + written rationale — the
  over-cap discipline) · `abort`.
- **Resume**: `grant_rounds` → the cap is raised by the grant, the flow re-enters
  `triage_fix_pending` for the open blocking findings. `abort` → `halted`.

#### 9. `flow_ship_signoff`
- **Trigger**: a QA round ends with engine-derived open blocking count 0; the
  engine writes the ship summary (RESULTS.md: regression matrix, round
  arithmetic, environmental failures, deliver diff summary) and blocks (rc10).
- **Actions**: `ship` (binds `effective_signoff_digest` = the signoff DELTA-CHAIN
  HEAD + `final_head{oid,ref}` + `plan_sha` + `ledger_digest` + `results_sha`;
  any later authority delta invalidates an already-authored ship decision — R3
  P0-3) · `no_ship` (rationale).
- **Resume**: `ship` → three-phase consume → `done` (terminal). `no_ship` →
  `halted` with the rationale recorded. v1 has NO auto-ship path.

### Engine-runtime checkpoints (not charter-declared; same decision protocol)

#### `inflight_recovery` *(engine-runtime)*
- **Trigger**: resume finds an unclosed InFlightOp for a MUTATING role
  (deliver/triage/qa) whose recomputed workspace fingerprint differs from the
  recorded pre-spawn fingerprint in ANY component; also a half-done external
  effect found during decision-journal reconciliation. (Read-only roles —
  plan/plan_review — re-spawn without a checkpoint.)
- **Actions**: `respawn` (human confirms re-dispatch after reviewing the
  presented fingerprint diff) · `revert_and_resume` (target fingerprint) ·
  `abort`.
- **Resume**: `respawn` → the interrupted spawn is re-dispatched from the
  recorded state. `revert_and_resume` → workspace restored first, then
  re-dispatch. `abort` → `halted`.

#### `qa_allowlist_violation` *(engine-runtime)*
- **Trigger**: the post-round allowlist guard (`quickfix/guard.check` against the
  ROUND baseline + charter `write_allowlist` + engine report-dir glob + protected
  surfaces) finds QA writes outside the allowlist — staged/unstaged/untracked/
  rename/symlink/gitlink/unexpected-commit all covered. The round's verdict is
  QUARANTINED (not triaged) while the checkpoint is open.
- **Actions**: `revert_and_resume` (target fingerprint; discard the violating
  writes) · `extend_allowlist` (allowlist_delta + rationale; appends a signed
  signoff delta whose content is the FULL post-change allowlist) · `abort`.
- **Resume**: `revert_and_resume` → the QA round re-runs against the restored
  baseline. `extend_allowlist` → the guard re-runs under the extended authority;
  clean ⇒ the quarantined verdict is released to the normal consume path.
  `abort` → `halted`. The engine NEVER reverts silently — only on the explicit
  human decision.

#### `budget_exceeded` *(engine-runtime; NOT decision-resumable in v1)*
- **Trigger**: the engine's injected-clock wall-clock guard finds elapsed time
  past `budget.max_wall_clock_minutes`, checked before dispatching any state
  handler. The flow writes this checkpoint (recording the state it halted in)
  and halts.
- **Actions**: NONE ingestible — honestly: the closed
  `flow-checkpoint-decision` checkpoint enum binds no action to
  `budget_exceeded`, so a decision file targeting it is schema-rejected.
- **Resume**: there is NO in-engine exit in v1. Raising the budget in the
  charter does not reopen the flow either — the engine fail-closes resume on
  ANY charter content drift (a mid-run charter edit would silently change
  routing/authority, and v1 has no authorized-charter-delta channel). A
  budget-halted flow is abandoned, or the work restarts as a fresh flow under
  a larger budget. An authorized budget-raise channel (signoff-delta style) is
  an explicit v2 / post-Cluster-B follow-up.

## §5 Plan / plan-review protocol

One round = one plan spawn (draft in R1; revise-against-ledger in RN) + one
plan-review spawn. The ENGINE materializes every plan version
(`docs/plans/<flow_id>/PLAN.md` + `PLAN.vN.md`, path → sha256 manifest
recorded in state) — the plan agent never writes files.

- **Convergence.** The loop advances to `plan_signoff_pending` when the
  ENGINE-DERIVED open blocking count (ledger: severity ∈ {P0,P1} ∧ status
  open) is 0. A verdict whose self-reported `blocking_count` disagrees with
  the derived value is a gate failure; loop decisions consume ONLY the
  derived value.
- **Ledger folding.** Verdict findings fold into the round ledger by stable
  id; an unraised previously-open finding is closed as fixed (the revision
  addressed it — plan-review-loop rule only). Broken id stability folds
  conservatively by the (severity, first-evidence-file, category) heuristic:
  a renamed re-raise inherits its first-seen round and open-streak, so it
  never counts as "new" and never resets a P0 streak.
- **Nonconvergence** (§4.3 #2, as built): completed review rounds ≥ the
  charter threshold (`tooling.plan_review.nonconvergence_review_threshold`,
  default 8), OR the same P0 open for 3 consecutive rounds, OR dry-stop (2
  consecutive rounds adding no new finding while still failing → contested).
  `rearm` re-arms the window; `re_scope` returns to plan with the signed
  human guidance projected into the next plan spawn.
- **Skill self-selection.** Plan verdicts may request catalog skills — cap 4
  CUMULATIVE across rounds, fail-closed (unknown / author-denylisted /
  charter-disabled ids rejected + recorded + surfaced next round). Accepted
  grants mount via a deep-copied charter overlay on plan + deliver/triage
  only — never qa or plan_review — and enter the per-role effective skill
  hashes that signing freezes.

## §6 Signoff, freeze & the delta chain

`--sign-plan` freezes the base digest over `{flow_id, PLAN sha256,
requirement snapshot sha256, charter hash, per-role effective skill hashes}`.
From then on EVERY post-sign spawn, eval-gate run, and terminal transition
first re-derives the digest live and compares — drift = STALE = fail-closed
into the `plan_signoff` checkpoint (a post-sign CHARTER edit never reaches
this comparison: resume refuses it outright, terminal in v1 — §4.2). The PLAN document is FROZEN until the
flow ends (runtime results go to the `RESULTS.md` sidecar; one optional
`docs:` backfill commit may follow the ship, outside the engine).

Post-sign authority changes travel ONLY as human-signed deltas appended to an
ordered chain: each delta binds the previous digest, the effective signoff
digest is the CHAIN HEAD, delta content (e.g. the full post-change allowlist)
enters the freshness basis, and appending a delta invalidates any ship
decision authored against the old head. Live delta kind in v1:
`extend_allowlist`; `extend_scope` is reserved (§4.2).

## §7 Deliver execution (operational order)

1. **Signoff freshness** — the deliver handler's first act.
2. **Scope preflight** — compile `do_not_touch` globs + load the protected
   baseline (fail-closed BEFORE spending a deliver session).
3. **PLAN audit commit** (R3 P0-5, isolated + reconcilable): the workspace
   must be clean except EXACTLY the engine-materialized `plan_doc.files`
   manifest (any other staged/unstaged/untracked change hard-fails — the
   engine never absorbs foreign work into a trusted baseline); every manifest
   file re-verified byte-exact; committed via an isolated index
   (`docs(flow): PLAN audit commit …`); parent linkage + changed-path set
   verified == the manifest; effect-journaled so a crash on either side
   reconciles. On a re-epoch (a new plan version after re-scope/re-sign) the
   PRE-EPOCH committed delta must first pass the scope gate under the live
   envelope — protected surfaces are never epoch-relative.
4. **Pre-deliver baseline** — the workspace fingerprint (`head_oid` +
   `symbolic_ref`) all scope gates measure from.
5. **Spawn deliver** (workspace_write, whole signed plan, one session). A
   `blocked` verdict hard-fails to a human — never silently retried.
6. **Scope gate** — the FULL change set (committed range + worktree state,
   renames both sides, symlink/submodule conservatism) vs `do_not_touch` +
   protected surfaces, classified per §4.2 (fires BEFORE the eval gate).
7. **Eval gate** — the engine deterministically runs `tooling.eval.cmd`
   (CWD = the per-gate artifacts dir `<run>/eval/runs/<label>/`;
   `$EVAL_RUN_DIR` = that dir; `$EVAL_REPO_DIR` = the work repo — the same
   CWD contract as the legacy driver; repo-anchored commands must
   `cd "$EVAL_REPO_DIR"` first). Evidence (stdout/stderr + tail hash) is
   audited. Failure ⇒ ONE re-spawn carrying the real failure tail (the burned
   retry is persisted BEFORE re-spawning); second failure ⇒
   `deliver_gate_hard_fail`. Timeout semantics: §4.2.
8. **Clean tree required** — uncommitted work is a hard fail (commits are the
   delivery unit).
9. **QA round-1 baseline captured** → `qa_pending`.

## §8 QA protocol (per round)

- **Round baseline**: a clean workspace fingerprint with the ONE deliberate
  exemption (§4.2 — uncommitted QA-allowlisted artifacts, inventoried
  path → sha).
- **HEAD equality** (`head_oid` AND `symbolic_ref`) is asserted BEFORE the QA
  spawn and AGAIN after it, before the verdict is consumed — backward reset,
  rewritten history, detached HEAD, and same-OID branch switches are refused.
- **Spawn QA** (different harness + model than deliver; the signed plan is
  the requirements document; findings need executed repros; false positives
  and environmental failures are reported separately — see the role card).
- **Allowlist gate** (post-hoc, fail-closed; coverage + quarantine semantics
  per flow-governance §4 F#4): the full round diff vs charter
  `write_allowlist` + the engine report-dir glob, protected surfaces excluded
  from any allowance. A violation QUARANTINES the verdict under a
  workspace-epoch stamp and pauses at `qa_allowlist_violation` (§4.3);
  release is the human's revert or a signed `extend_allowlist` delta. The
  engine never reverts silently.
- **Verdict consumption**: schema-validated; the engine re-derives the
  blocking count from findings + ledger (self-report mismatch = gate
  failure); the round folds into the ledger (QA rule: only an accepted
  triage closes a finding — unraised findings do NOT auto-close).
- **Advance decision** (explicit boundary, §4.3 #8): derived open blocking
  0 ⇒ `ship_signoff_pending`. Blocking > 0 ∧ `qa_round <` cap (charter
  `tooling.qa.loop.max_rounds`, default 3) ⇒ `triage_fix_pending`.
  `qa_round ≥` cap with blocking ⇒ `qa_round_cap_exceeded`. Dry-stop with
  blocking ⇒ `qa_triage_deadlock`.

## §9 Triage & fix loop

The Flow Deliver Agent (Implementer) in triage mode is the ONLY disposition
author (F#5). Per round:

1. **Dispositions** — every open blocking finding id gets exactly one
   (`accepted` | `rejected` + WRITTEN rationale). A missing disposition, or
   one naming an unknown id, is a gate failure. Rejections are recorded
   permanently; a QA re-raise next round turns the finding `contested` and
   escalates to per-finding human arbitration (§4.3 #7). Triage can never
   overwrite the human-owned `contested`/`resolved` statuses.
2. **Fix commit** — accepted fixes land as ONE commit
   (`fix(scope): 闭合 qa 评审 R<n> 的 N×P0+M×P1`), staged path-by-path (never
   `git add -A` — QA's uncommitted artifacts stay out). `commit_ref` is null
   iff every disposition is rejected; otherwise the engine verifies the
   commit exists and is NEW since the round baseline.
3. **Scope gates** — this round's delta AND the cumulative delta vs the
   signed plan, classified per §4.2 (every triage round, not just the first
   deliver).
4. **Post-triage eval gate** — same semantics as §7 step 7 (one bounded
   retry, then `deliver_gate_hard_fail`); a failed gate never enters the next
   QA round.
5. **Baseline refresh** — the next round's QA baseline is the new clean HEAD
   (with the §4.2 exemption); `qa_round` increments → `qa_pending`.

## §10 Halt criteria (summary table)

| Condition | Checkpoint / exit | Resumable? |
|---|---|---|
| Flow charter + snapshot ready, pre-spawn | `mission_start` (rc10) | yes — proceed / abort |
| Review threshold / P0 streak / dry-stop | `plan_review_nonconvergence` (rc10) | yes — rearm / re_scope / abort |
| Plan review PASS | `plan_signoff` (rc10) | yes — `--sign-plan` + `--resume` |
| Charter-scope violation (deliver/triage) | `scope_deviation` (rc10) | yes — revert / abort (extend_scope v2) |
| Tier-0 protected-surface touch (deliver/triage) | `forbidden_list_redline` (rc10) | yes — revert / abort ONLY |
| Eval gate failed after retry; any spawn hard-fault | `deliver_gate_hard_fail` (rc10) | yes — retry / re_scope / abort |
| QA writes outside the allowlist (incl. any QA commit) | `qa_allowlist_violation` (rc10) | yes — revert / extend_allowlist / abort |
| Rejected finding re-raised; QA dry-stop with blocking | `qa_triage_deadlock` (rc10) | yes — arbitrate / abort |
| Round cap reached with open blocking | `qa_round_cap_exceeded` (rc10) | yes — grant_rounds / abort |
| Open blocking 0 after a QA round | `flow_ship_signoff` (rc10) | yes — `--sign-ship` / no_ship |
| Mutating-role fingerprint mismatch on resume; half-done effect | `inflight_recovery` (rc10) | yes — respawn / revert / abort |
| Wall-clock budget exceeded | `budget_exceeded` → halted | NO (v1 terminal — §4.2) |
| Human abort / no_ship | halted (rc11) | no (terminal, rationale recorded) |

## §11 Severity rubric

The canonical severity rubric for ALL flow judging — plan review and QA,
every round — is `governance/flow-governance.md` §6, mirrored verbatim into
the prompts by `engine-kit/flow/prompts.py::severity_rubric_block` (a drift
guard pins doc-vs-prompt equality). This document deliberately does NOT
restate it: blocking arithmetic, the P2 rule, and engine-side derivation are
defined there, once.

## §12 Commit conventions

| Author | Convention | Notes |
|---|---|---|
| Flow Deliver (Implementer), deliver mode | `feat(<scope>): <what>` | logically grouped commits; tree CLEAN on return |
| Flow Deliver (Implementer), triage mode | `fix(scope): 闭合 qa 评审 R<n> 的 N×P0+M×P1` | ONE commit per round; N/M = accepted counts; staged path-by-path |
| Engine (PLAN audit) | `docs(flow): PLAN audit commit …` | isolated index; changed paths == the plan manifest, verified |
| Post-ship backfill (optional, human/engine-external) | `docs: 回填 §8/§9` | the one permitted PLAN edit, AFTER the flow ends |
| Flow QA Agent | — NEVER commits | any QA commit routes to quarantine + revert (§4.2) |

Nobody rewrites history past an engine-recorded baseline; commits are the
delivery unit; the engine's audit chain + transcripts record every spawn.

## §13 Round-arithmetic requirements

- The ship summary (`RESULTS.md`) MUST carry the round arithmetic table —
  `| 轮次 | 范围 | 报出 | 处置 | 剩余 |` — generated by the ENGINE from the
  round ledger (never hand-authored): per QA round the findings reported,
  the disposition split (fixed / rejected / resolved), and the open
  remainder, plus the 合计 row. The ledger is authoritative; a verdict's
  self-reported arithmetic never overrides it.
- Ship requires derived open blocking = 0 and binds the LEDGER DIGEST (one
  of the five ship bindings) — post-summary ledger movement invalidates the
  decision.
- Exceeding the QA round cap requires the human's `grant_rounds` decision
  with a WRITTEN rationale (the over-cap discipline, §4.3 #8); the grant and
  rationale are journaled and visible in the checkpoint record.
- Environmental failures are listed in their own RESULTS section and never
  enter the arithmetic.

---

End of flow loop.
