---
title: Compact flow-plan-review prompt — projection mirror (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: engine-kit/flow/prompts.py::project_plan_review_prompt (the projection IS the runtime authority)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  Engine-projected — nobody hand-authors an instance. This template MIRRORS
  project_plan_review_prompt so the reviewer contract is human-readable.
  SYNC OBLIGATION: the literal blocks marked below are pinned by drift-guard
  tests (engine-kit/flow/tests/test_templates.py); the severity rubric is
  CITED, never copied — its canonical home is governance/flow-governance.md
  §6 and test_prompts pins prompt-vs-doc equality.
---

# Compact flow-plan-review prompt (engine-projected; do not hand-author)

Projection shape, in order:

```
# Flow Plan-Review Agent — flow `<flow_id>`, round <N>
<role intro: ADVERSARIAL, read-only, independent harness/model; judge ONLY
 the plan document>

## Review method (be adversarial, be concrete)
<verify every file:line claim; hunt design flaws; demand executable-as-
 written; locked decisions re-litigated only on demonstrated defect>

## Plan under review
<!-- PROJECTED: engine-materialized plan path + sha256 + plan markdown verbatim -->

## Severity rubric (canonical — the same bar every round)
<!-- PROJECTED: prompts.severity_rubric_block — mirrors governance/flow-governance.md §6 verbatim; CITE, never copy -->

## Finding-id stability contract
<!-- PROJECTED: prompts.finding_id_stability_block -->

[if locked decisions exist]
## Locked decisions (append-only; re-litigate only on demonstrated defect)
<!-- PROJECTED: locked decisions list -->

## Round history            [round 1: "Round 1 — no prior rounds."]
<!-- PROJECTED: RoundLedger.render_for_prompt(plan_review) — see
     templates/flow/flow-triage-ledger.md for the rendered shape -->
## Round-N discipline       [round ≥ 2 only]
<judge only the revised plan; do NOT re-raise resolved findings unless the
 resolution itself is defective — then the SAME id with the defect named;
 same severity bar as round 1>

## Output contract (schemas/flow/flow-plan-review-verdict.schema.json)
```

Pinned literal blocks (drift-guarded):

- The strict grammar framing: a `## Findings` list, every finding tagged
  `[P0|P1|P2]`, closed by `## Verdict` with the exact line
  `VERDICT: PASS/FAIL (N P0, M P1)` — returned as ONE JSON object mapping
  that grammar.
- `"schema": "flow-plan-review-verdict@1"` — findings with `id`, `severity`,
  `evidence` (`file:line` citations), `rationale`, `claim_verified`,
  `category`; `decision` pass/fail; `blocking_count` (comparison-only — the
  ENGINE derives the authoritative count).
- "`decision` MUST be `pass` iff you report ZERO open P0/P1 findings."
- "`claim_verified` is true ONLY if you verified the claim against the cited
  evidence IN THIS SESSION."
