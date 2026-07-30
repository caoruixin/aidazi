---
title: Flow triage ledger — rendered projection shapes (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: engine-kit/flow/ledger.py::RoundLedger.render_for_prompt + engine-kit/flow/qa_loop.py::render_reverify_context + engine-kit/flow/prompts.py::project_ship_summary (the renderers ARE the runtime authority)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  The engine round-ledger REPLACES the 400-1100 prompt lines a human used to
  re-paste every round: round history, disposition state, rejection
  rationales, out-of-scope list, environment pitfalls, round arithmetic. This
  template documents the THREE rendered shapes so humans can read what the
  prompts carry. SYNC OBLIGATION: header/table literals below are pinned by
  drift-guard tests (engine-kit/flow/tests/test_templates.py); change the
  renderers and this file together. The persisted artifact is
  <run>/round-ledger.json (schemas/flow/flow-round-ledger.schema.json,
  fail-closed both ways).
---

# Flow triage ledger — the rendered projection shapes

## 1. Round history (`RoundLedger.render_for_prompt`, both phases)

Injected into plan-revision, plan-review-RN, and triage prompts:

```
### Round history (engine round-ledger — authoritative)

| Round | Findings (id [sev] status) | Dispositions this round | Open blocking after |
|---|---|---|---|
| 1 | QA-1 [P0] open; QA-2 [P1] rejected | QA-1 new; QA-2 new | 1 |
| 2 | QA-1 [P0] fixed; QA-2 [P1] contested | QA-1 open→fixed; QA-2 rejected→contested | 0 |

Open findings (address each one, or respond to it explicitly):
- <id> [<sev>] first seen R<n>

Scope manifest (engine-enforced envelope):
- plan sha256: `<sha>`
- locked decisions: / do_not_touch: / deliberately not delivered: …

Environment fixtures / known pitfalls:
- <id>: <note>
```

Finding statuses: `open → fixed | rejected | contested | resolved`
(engine-owned state machine; a rejected finding re-raised by QA becomes
`contested` — deadlock fuel; `resolved` is human-arbitrated, permanent).

## 2. Re-verification context (`qa_loop.render_reverify_context`, QA round ≥ 2)

```
## Re-verification context (QA round <N>)

<the round-history block above, phase = qa>

### 重点复核 (focus of this round)
- <id> [<sev>] was FIXED (fix commit `<sha>`) — re-verify the fix REALLY
  closes it before you drop it.

### Rejected findings (written rationale on record)
- <id> [<sev>] rejected: <rationale> — re-raise ONLY if you still disagree;
  a re-raise escalates to human arbitration.

### Human-arbitrated (closed — do not re-raise)
- <id> [<sev>] resolved: <rationale>
```

## 3. Ship-summary round arithmetic (`prompts.project_ship_summary` → RESULTS.md)

The engine-generated table the human signs against (flow-loop.md §13 —
never hand-authored; the ledger is authoritative):

```
## Round arithmetic (engine round-ledger — authoritative)

报出 counts BLOCKING (P0+P1) findings raised that round — P2s appear in the ledger but are never counted here.

| 轮次 | 范围 | 报出 | 处置 | 剩余 |
|---|---|---|---|---|
| R1 | qa | 2 | fixed 1 / rejected 1 / resolved 0 | 0 |
| **合计** | qa | 2 | 2 | 0 |
```

RESULTS.md additionally carries the regression matrix (engine-run eval
gates), the environmental-failures list (never blocking), and the deliver
diff summary (committed + uncommitted paths) — all deterministic pure
renders, so an unchanged state regenerates byte-identical content and the
ship decision's `results_sha` stays bindable.
