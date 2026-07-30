# Flow-mode real canary — env-gated runbook (BILLABLE; not run by CI)

A minimal, reproducible recipe for ONE real end-to-end flow run:
plan (claude_code) → plan-review (codex) → 👤 `--sign-plan` → deliver
(claude_code) → QA (codex) → 👤 `--sign-ship`. It exists so the E2E
verification agent (and any maintainer) can exercise the real-adapter path
without inventing a scenario. Everything here is inert until BOTH gates are
open:

- env: `AIDAZI_ALLOW_REAL_ADAPTER=1` (child env only — per the real-CLI
  env-gate rule), and
- flag: `--allow-real` on every CLI call.

Without them the same commands run against mock adapters and fail closed on
the first spawn (no canned table) — that refusal is itself a useful preflight.

## 0. Prerequisites

- `claude` CLI authenticated (plan/deliver) and `codex` CLI authenticated
  (plan_review/qa) — models per `charter.canary.yaml`; edit to taste but KEEP
  author≠judge harness AND model (the validator refuses otherwise).
- python3.12 + PyYAML from the framework checkout.
- ~10-40 min wall-clock and real API/subscription spend. The charter budget
  caps the run at 120 min.

## 1. Create the target repo (throwaway)

Everything the seed creates is COMMITTED in the seed commit — the deliver
entry requires a workspace clean except the engine-materialized PLAN docs,
so an untracked charter/requirement would deterministically hard-fail there.
`__pycache__/` is gitignored because the ENGINE's own eval gate imports
python from the repo (the engine also auto-cleans new untracked eval
byproducts, audited — the gitignore keeps the noise out entirely).

```bash
export AIDAZI=~/projects/aidazi          # your framework checkout
export WORK=$(mktemp -d /tmp/flow-canary-XXXX)
git -C "$WORK" init -q -b main
printf '.orchestrator/\n__pycache__/\n' > "$WORK/.gitignore"
mkdir -p "$WORK/src" "$WORK/docs"
printf 'def add(a, b):\n    return a + b\n' > "$WORK/src/calc.py"
cp "$AIDAZI/examples/flow-canary/requirement.canary.md" "$WORK/docs/requirement.md"
cp "$AIDAZI/examples/flow-canary/charter.canary.yaml"   "$WORK/charter.flow.yaml"
git -C "$WORK" add -A && git -C "$WORK" -c user.name=canary -c user.email=c@x commit -qm 'chore: seed'
python3.12 "$AIDAZI/engine-kit/validators/charter_validator.py" "$WORK/charter.flow.yaml"
```

## 2. Drive the flow

```bash
cd "$WORK"
FLOW=canary-01
RUN() { AIDAZI_ALLOW_REAL_ADAPTER=1 python3.12 "$AIDAZI/engine-kit/flow/cli.py" \
        --charter charter.flow.yaml --repo-dir . --flow-id $FLOW --allow-real "$@"; }

RUN --requirement docs/requirement.md          # rc10 @ mission_start
# author proceed.json against the pause (digest recipe is in the checkpoint md
# under .orchestrator/flow/$FLOW/checkpoints/), then:
RUN --decision proceed.json                    # plan ↔ review rounds → rc10 @ plan_signoff
# read docs/plans/$FLOW/PLAN.md, then:
RUN --sign-plan --signer "$USER"               # rc0 (signing act)
RUN --resume                                   # deliver → eval gate → QA rounds → rc10 @ flow_ship_signoff
# read docs/plans/$FLOW/RESULTS.md + git log/diff, then:
RUN --sign-ship --signer "$USER"               # rc0 — DONE, shipped
```

Any other rc10 pause is a real checkpoint (scope_deviation /
qa_allowlist_violation / deadlock / cap / nonconvergence / hard-fail):
resolve per `process/flow-loop.md` §4.3 with a decision file, then
`RUN --decision <file>`. rc11 = you ended it (abort / no_ship). rc1/rc2 =
error / invalid — read the message.

## 3. What PASS looks like (verify before calling it green)

1. `state.json` ends `"state": "done"`; the decision journal's last entry is
   the consumed `ship` decision.
2. `docs/plans/$FLOW/PLAN.md` exists, engine-audit-committed
   (`docs(flow): PLAN audit commit …` in `git log`), sha-matching the signoff.
3. Deliver commits (`feat(...)`) implement the requirement; the QA rounds are
   in `round-ledger.json` with engine-derived blocking 0 at the end; any fix
   round used the `fix(scope): 闭合 qa 评审 R<n> …` convention.
4. `RESULTS.md` carries the regression matrix + round-arithmetic table
   consistent with the ledger.
5. The audit chain verifies:
   `python3.12 -c "import sys; sys.path[:0]=['$AIDAZI/engine-kit/audit'];
   import audit_log; print(audit_log.verify_chain(
   '.orchestrator/flow/$FLOW/audit/flow-$FLOW.jsonl').ok)"` → `True`.
6. QA wrote only under its allowlist + report dirs (the run would have paused
   otherwise — absence of `qa_allowlist_violation` checkpoints is the proof).

## 4. Cleanup

`rm -rf "$WORK"` — the canary leaves nothing outside it.

## Known-honest-limits for the canary reader

`budget_exceeded` is terminal (restart fresh); QA shares the worktree (v1);
prose-level scope drift is judged by QA + you at gate 2, not by the path
guard; the eval cmd must not read QA-allowlisted dirs
(`governance/flow-governance.md` §8 has the full list).
