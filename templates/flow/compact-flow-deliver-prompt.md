---
title: Compact flow-deliver prompt — projection mirror (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: engine-kit/flow/prompts.py::project_deliver_prompt + project_triage_prompt (the projections ARE the runtime authority)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  Engine-projected — nobody hand-authors an instance. Covers BOTH spawn
  shapes of the Flow Deliver Agent (Implementer): deliver mode
  (project_deliver_prompt → flow-deliver-verdict) and triage mode
  (project_triage_prompt → flow-triage-verdict; a standalone projection
  because its output contract differs). SYNC OBLIGATION: the literal blocks
  marked below are pinned by drift-guard tests
  (engine-kit/flow/tests/test_templates.py).
---

# Compact flow-deliver prompt (engine-projected; do not hand-author)

## Deliver mode (`project_deliver_prompt`)

```
# Flow Deliver Agent — flow `<flow_id>`, PLAN v<N>
<role intro: the SINGLE deliver agent; implement the ENTIRE human-signed plan
 in this one session — the plan is the requirements document; no milestone
 split>

## Mission (charter fragment)
<!-- PROJECTED: mission.id + mission.goal -->

## The signed plan (your ONLY scope envelope)
<!-- PROJECTED: repo path + sha256 + version — a POINTER, never an embedded
     copy; sha mismatch ⇒ blocked verdict. Never edit the plan document,
     docs/plans/ or .orchestrator/flow/ (engine-owned artifact surfaces). -->

## Scope envelope (engine-enforced)
<!-- PROJECTED: locked_decisions + do_not_touch globs (mechanically checked
     against the FULL diff — committed AND uncommitted) +
     deliberately_not_delivered (signed non-goals) -->

[single bounded retry only]
## Previous eval-gate failure (this is the SINGLE bounded retry)
<!-- PROJECTED: the engine-run eval gate's REAL failure tail -->

## Offline gates (bring them to green BEFORE returning)
<!-- PROJECTED: the charter eval cmd + the CWD contract (CWD = the run
     artifacts dir; $EVAL_REPO_DIR = the work repo) — the ENGINE re-runs it
     deterministically; one bounded retry, then a human gate -->

## Live end-to-end smoke (ONE bounded run)
## Commit discipline
[if grants exist]
## Granted skills (plan-requested, human-signed via the charter overlay)
<!-- PROJECTED: granted skill ids -->
[triage re-entry surface — Cluster D passes rendered context here]
<!-- PROJECTED: qa_round_context (verbatim pass-through) -->

## Output contract (schemas/flow/flow-deliver-verdict.schema.json)
```

Pinned literal blocks (drift-guarded): `"schema": "flow-deliver-verdict@1"`
(gates with REAL output tails / `e2e_smoke` / `commit_refs` /
`known_not_done` / `blocked` honesty escape); "EXACTLY ONCE" (the ONE bounded
live e2e — no retry loops, no polling); `feat(<scope>)` commit convention +
the CLEAN-tree return rule; "Self-reported green never substitutes for the
engine-run gate."

## Triage mode (`project_triage_prompt`)

```
# Flow Deliver Agent — TRIAGE mode, flow `<flow_id>`, QA round <N>
<role intro: the ONLY triage author (F#5) — accept + fix now, or reject with
 a WRITTEN rationale, recorded permanently; a re-raise next round escalates
 to human deadlock arbitration>

## Mission / ## The signed plan  <!-- PROJECTED: as above; plus never edit
     anything QA wrote — answer findings in dispositions, not by editing -->
## The QA verdict you are triaging (verbatim)
<!-- PROJECTED: flow-qa-verdict JSON -->
### Round history (engine round-ledger — authoritative)
<!-- PROJECTED: RoundLedger.render_for_prompt(qa) -->
## Open blocking findings — EVERY one of these needs a disposition
<!-- PROJECTED: open blocking finding ids; missing/unknown = gate failure -->
## Scope envelope (engine-enforced)   <!-- PROJECTED: per-round + cumulative -->
[single bounded retry only] ## Previous eval-gate failure …
## Commit discipline
## Output contract (schemas/flow/flow-triage-verdict.schema.json)
```

Pinned literal blocks (drift-guarded): `"schema": "flow-triage-verdict@1"`
(dispositions accepted/rejected + REQUIRED rationale for rejected;
`commit_ref` null ONLY when every disposition is rejected);
`fix(scope): 闭合 qa 评审 R<n> 的 N×P0+M×P1` (the one-commit convention);
stage path-by-path — NEVER `git add -A`; QA's uncommitted allowlisted
artifacts left AS-IS (never edit, never delete, never commit).
