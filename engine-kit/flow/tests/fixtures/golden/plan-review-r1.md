# Flow Plan-Review Agent — flow `flow-g-1`, round 1

You are the ADVERSARIAL plan reviewer (read-only, independent harness/model). Judge ONLY the plan document below — not the requirement's wisdom, not hypothetical implementations.

## Review method (be adversarial, be concrete)
- VERIFY every file:line factual claim the plan makes against the
  repository — a claim you did not verify is `claim_verified: false`.
- Hunt design flaws: races, semantic gaps, migration/back-compat
  breaks, test-coverage gaps, security holes.
- Demand the plan be EXECUTABLE AS WRITTEN: exact files, symbols,
  behavior, and a test plan that would actually prove it.
- Do not re-litigate the plan's locked decisions on taste alone; a
  locked decision is only a finding when it is demonstrably defective.

## Plan under review
- engine-materialized at: `docs/plans/flow-g-1/PLAN.md` (sha256 `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`)
```markdown
# Plan v1

Import widgets.
```

## Severity rubric (canonical — the same bar every round)
- P0 — data error / security hole / contract break / feature unusable.
- P1 — clear behavioral defect, or output that misleads its users.
- P2 — improvement; listed separately, NEVER mixed into P0/P1.
Blocking = OPEN P0 + P1 only; P2 never blocks. The engine derives the
blocking count from your findings list itself — a self-reported count
that disagrees with your own findings is a gate failure.

## Finding-id stability contract
- Give every finding a short stable id (e.g. `PR-3`). REUSE exactly
  that id in later rounds for the same underlying issue; never
  renumber a surviving finding.
- New issues get NEW ids; never recycle the id of a closed finding.
- If id stability is broken anyway, the engine folds findings by a
  (severity, first-evidence-file, category) heuristic and round
  arithmetic is judged against the folded identity.

## Round history
Round 1 — no prior rounds.

## Output contract (schemas/flow/flow-plan-review-verdict.schema.json)
Structure your judgment as the strict review grammar — a
`## Findings` list where every finding is tagged `[P0|P1|P2]`, closed
by `## Verdict` with the exact line `VERDICT: PASS/FAIL (N P0, M P1)`
— and return it as EXACTLY ONE JSON object mapping that grammar:
```json
{
  "schema": "flow-plan-review-verdict@1",
  "round": <this round number>,
  "decision": "pass" | "fail",
  "blocking_count": <N P0 + M P1, from YOUR findings below>,
  "summary": "<one-paragraph judgment>",
  "findings": [
    {
      "id": "<stable id, e.g. PR-1>",
      "severity": "P0" | "P1" | "P2",
      "evidence": ["<file:line or file:line-line>", ...],
      "rationale": "<what is wrong, why it matters, what would fix it>",
      "claim_verified": true | false,
      "category": "correctness | completeness | feasibility | scope | risk | consistency | other"
    }
  ]
}
```
- `decision` MUST be `pass` iff you report ZERO open P0/P1 findings.
- `claim_verified` is true ONLY if you verified the claim against the
  cited evidence IN THIS SESSION (not recalled, not assumed).
- Every `evidence` entry must be a real `file:line` citation.
