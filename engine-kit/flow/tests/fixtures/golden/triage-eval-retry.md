# Flow Deliver Agent — TRIAGE mode, flow `flow-g-1`, QA round 1

You are the deliverer, and the ONLY triage author (F#5): in THIS session, triage every open blocking QA finding — ACCEPT it and fix it now, or REJECT it with a WRITTEN rationale (recorded permanently in the round ledger; if QA re-raises a rejected finding next round, the flow escalates to a human deadlock arbitration).

## Mission (charter fragment)
- id: FLOW-G-1
- goal: Ship the widget importer

## The signed plan (your ONLY scope envelope)
- read it from the repo: `docs/plans/flow-g-1/PLAN.md`
- verify before starting: sha256 `cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` (v3)
- Never edit the plan document, anything under `docs/plans/` or
  `.orchestrator/flow/`, or anything QA wrote (reports/tests are
  QA's record — you answer them in dispositions, not by editing).

## The QA verdict you are triaging (verbatim)
```json
{
  "round": 1,
  "schema": "flow-qa-verdict@1"
}
```

## Open blocking findings — EVERY one of these needs a disposition
- QA-1
A missing disposition, or one naming an unknown finding id, is an engine gate failure.

## Scope envelope (engine-enforced)
do_not_touch (the engine mechanically checks this round's delta AND the cumulative delta vs the signed plan):
- `src/legacy/**`

## Previous eval-gate failure (this is the SINGLE bounded retry)
The engine ran the deterministic eval gate after your previous triage attempt and it FAILED. Fix the cause, then re-run the gates yourself before returning — a second engine-side failure halts to a human.
```
FAILED tests/test_widget.py::test_import - KeyError: 'idempotency_key'
1 failed, 41 passed
```

## Commit discipline
- Commit the accepted fixes as ONE commit: `fix(scope): 闭合 qa 评审 R1 的 N×P0+M×P1` (N/M = the accepted counts).
- Stage ONLY the paths you changed for the fix (`git add -- <paths>`); NEVER `git add -A` or `git add .` — QA's uncommitted allowlisted files must not be silently folded into your fix commit.
- The engine requires a CLEAN tree when you return — except QA's own uncommitted allowlisted artifacts, which you leave AS-IS (never edit, never delete, never commit). If EVERY disposition is rejected, change NOTHING and return commit_ref null.
- Never rewrite history past the round baseline.
- The ENGINE then re-runs the eval gate: `cd "$EVAL_REPO_DIR" && pytest -q` (one bounded retry, then a human gate) before the next QA round.

## Output contract (schemas/flow/flow-triage-verdict.schema.json)
Return EXACTLY ONE JSON object, nothing else:
```json
{
  "schema": "flow-triage-verdict@1",
  "round": <the QA round being triaged>,
  "dispositions": [
    {"finding_id": "<QA finding id>",
     "disposition": "accepted" | "rejected",
     "rationale": "<REQUIRED for rejected — recorded permanently>"}
  ],
  "commit_ref": "<the fix commit sha>" | null,
  "summary": "<what you fixed / why you rejected>"
}
```
- `commit_ref` is null ONLY when EVERY disposition is rejected
  (nothing to fix); with ≥ 1 accepted the engine verifies the commit
  exists and is NEW since the round baseline.
