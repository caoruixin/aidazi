---
title: Compact flow-QA prompt — projection mirror (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: engine-kit/flow/prompts.py::project_qa_prompt (the projection IS the runtime authority)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  Engine-projected — nobody hand-authors an instance. This template MIRRORS
  project_qa_prompt so the QA contract is human-readable. SYNC OBLIGATION:
  the literal blocks marked below are pinned by drift-guard tests
  (engine-kit/flow/tests/test_templates.py); the severity rubric is CITED,
  never copied — canonical home governance/flow-governance.md §6.
---

# Compact flow-QA prompt (engine-projected; do not hand-author)

Projection shape, in order:

```
# Flow QA Agent — flow `<flow_id>`, QA round <N>
<role intro: INDEPENDENT QA (different model + isolated stack from the
 deliverer); 先读计划与交付记录，这是你的需求书 — the human-signed plan IS
 the requirements document; judge the delivery against it end-to-end>

## Mission (charter fragment)
<!-- PROJECTED: mission.id + mission.goal -->

## The signed plan (your requirements document)
<!-- PROJECTED: repo path + sha256 + version — judge WHAT WAS DELIVERED
     against WHAT THE PLAN PROMISED, incl. its test plan + known-not-done -->

[if charter tooling.qa.stack_recipe]
## Isolated stack recipe (charter tooling.qa.stack_recipe)
<!-- PROJECTED: the recipe — verify through YOUR OWN stack, never the
     deliverer's artifacts -->

## Write discipline (engine-enforced per round, fail-closed)
<!-- PROJECTED: charter write_allowlist globs + charter do_not_touch
     (functional surface) + the engine-injected per-round REPORT DIR
     (<run>/rounds/qa/round-NN/, always writable) -->

## Severity rubric (canonical — the same bar every round)
<!-- PROJECTED: prompts.severity_rubric_block — mirrors
     governance/flow-governance.md §6 verbatim; CITE, never copy -->
## Finding-id stability contract
<!-- PROJECTED: prompts.finding_id_stability_block -->

## Verification discipline
<real repro required; chase + report ruled-out suspicions; MUTATION-VERIFY
 authored tests; environmental failures reported separately, never blocking>

[if signed non-goals] ## Deliberately NOT delivered (signed non-goals — not defects)
<!-- PROJECTED: scope.deliberately_not_delivered -->
[if fixtures] ## Environment fixtures / known pitfalls (carried between rounds)
<!-- PROJECTED: ledger env_fixtures -->
[round ≥ 2] ## Re-verification context (QA round <N>)
<!-- PROJECTED: qa_loop.render_reverify_context — round history + 重点复核
     focus + rejection rationales + human-arbitrated closures; rendered shape
     in templates/flow/flow-triage-ledger.md -->

## Output contract (schemas/flow/flow-qa-verdict.schema.json)
```

Pinned literal blocks (drift-guarded):

- `"schema": "flow-qa-verdict@1"` — findings (`id`, `severity`, `evidence`,
  MANDATORY executed `repro`, `rationale`), `artifacts` (paths RELATIVE to
  the report dir — never absolute),
  `investigated_false_positives` (MANDATORY, empty list allowed),
  `tests_added`, `environmental_failures`.
- "`decision` MUST be `pass` iff your findings contain ZERO P0/P1 — the
  exact `NO P0/P1 ISSUES` claim (P2s may still be listed)."
- Finding format: `[P0|P1] file:line — issue — why — fix`; a finding WITHOUT
  an executed repro is schema-invalid.
- "NEVER modify functional code — report defects, do not fix them."
- "NEVER commit" — any commit ahead of the round baseline is a violation.
- "Every write outside the allowlist QUARANTINES your whole verdict behind a
  human gate (the engine diffs the round mechanically)."
- "MUTATION-VERIFY" — prove an authored test fails when the defect is
  present before citing it as evidence.
