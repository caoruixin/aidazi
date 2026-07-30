---
title: Compact flow-plan prompt — projection mirror (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: engine-kit/flow/prompts.py::project_plan_prompt (the projection IS the runtime authority)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  UNLIKE legacy compact templates, nobody hand-authors an instance of this
  file: the ENGINE projects the flow_plan spawn prompt purely from state via
  project_plan_prompt (golden-tested byte-exact). This template MIRRORS that
  projection so humans can read/review the contract without running the
  engine. SYNC OBLIGATION: the literal blocks marked below are pinned by
  drift-guard tests (engine-kit/flow/tests/test_templates.py); change
  prompts.py and this file together.
---

# Compact flow-plan prompt (engine-projected; do not hand-author)

Projection shape, in order (`<!-- PROJECTED: … -->` = rendered from live
state at spawn time):

```
# Flow Plan Agent — flow `<flow_id>`, round <N>
<role intro: produce a professional, executable-as-written plan; you do not
 implement and do not write files — the engine materializes and versions it>

## Mission (charter fragment)
<!-- PROJECTED: mission.id + mission.goal -->

## Requirement (engine snapshot — the running authority)
<!-- PROJECTED: requirement.snapshot.md verbatim -->

## Plan document contract (the 11-section skeleton — all sections present, in order)
<!-- PROJECTED: prompts.PLAN_SECTIONS — mirrored by templates/flow/flow-plan-doc.md -->

[round ≥ 2 only]
## Current plan (v<N-1> — revise THIS document)
<!-- PROJECTED: current plan markdown verbatim -->
## Latest plan-review verdict (verbatim)
<!-- PROJECTED: latest flow-plan-review-verdict JSON -->
### Round history (engine round-ledger — authoritative)
<!-- PROJECTED: RoundLedger.render_for_prompt(plan_review) -->
## Locked-decision rule (append-only)
<!-- PROJECTED: currently locked decisions -->
[if a signed re_scope decision exists]
## HUMAN re-scope guidance (a signed decision — binding)
<!-- PROJECTED: the decision's rationale -->

## Skill self-selection (optional, fail-closed)
<!-- PROJECTED: closed catalog index + previously REJECTED skill requests -->

## Output contract (schemas/flow/flow-plan-verdict.schema.json)
```

Pinned literal blocks (drift-guarded — the projection carries these exactly):

- `"schema": "flow-plan-verdict@1"` — the verdict envelope with
  `plan_markdown`, `requested_skills`, `locked_decisions`,
  `scope.do_not_touch`, `scope.deliberately_not_delivered`,
  `responses_to_findings`.
- "You are READ-ONLY: the ENGINE writes docs/plans/<flow_id>/PLAN.md" — the
  no-file-writes rule.
- "requested_skills ⊆ catalog" — cap 4, role-compatible, never qa/plan_review
  (judge independence); rejected ids are recorded, never silently dropped.
- Round ≥ 2 MUST carry a `responses_to_findings` entry for EVERY open finding
  id (engine cross-checks coverage).
- `scope.do_not_touch` "is mechanically enforced against the deliver diff
  later — author it deliberately."

Severity/blocking wording is NOT part of this prompt (the plan agent judges
nothing); the canonical rubric lives in `governance/flow-governance.md` §6
for the judge prompts.
