---
title: Flow Loop (experimental)
doc_tier: process
doc_category: live
status: current
implementation_status: partial
source_of_truth: this file (checkpoint semantics §4.3); docs/plans/flow-orchestration/PLAN.md is the delivery-time requirements doc
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
supersedes: []
superseded_by: null
load_discipline: on-demand
size_target: 24KB
split_trigger: if any single section grows past 8KB, split that section into a flow-loop extension doc
notes: >
  G1 SKELETON — this document currently lands ONLY §4.3 (the canonical
  trigger/action/resume definitions for the flow MANDATORY_CHECKPOINTS, delivered
  ahead of the engine per PLAN §6 cluster G1 so the engine clusters implement
  against a fixed contract). Every other section (§1-§4.2, §5+, §12 commit
  discipline, §13 round arithmetic) is RESERVED and lands with cluster G3.
  This doc does not restate process/delivery-loop.md; flow governance substance
  lands in governance/flow-governance.md (cluster G2).
---

# Flow Loop (experimental — charter opt-in via `orchestration_mode: flow`)

> G1 partial document. Sections other than §4.3 are reserved (see front-matter).
> The flow engine (`engine-kit/flow/`) and the flow governance doc
> (`governance/flow-governance.md`) land in later clusters; until then
> `docs/plans/flow-orchestration/PLAN.md` is the authoritative requirements doc.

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
  residual; the engine cannot prove what the eval command reads).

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
