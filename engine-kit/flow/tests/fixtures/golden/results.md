# RESULTS — flow `flow-g-1`

- mission: FLOW-G-1 — Ship the widget importer
- signed plan: `docs/plans/flow-g-1/PLAN.md` (sha256 `cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc`, v3)
- effective signoff digest (delta-chain head): `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`
- final head: `dddddddddddddddddddddddddddddddddddddddd` on `refs/heads/main`

## Regression matrix (engine-run eval gates)

| gate | cmd | exit | ok |
|---|---|---|---|
| deliver-s0003 | `cd "$EVAL_REPO_DIR" && pytest -q` | 0 | PASS |
| triage-s0005 | `cd "$EVAL_REPO_DIR" && pytest -q` | 0 | PASS |

## Round arithmetic (engine round-ledger — authoritative)

报出 counts BLOCKING (P0+P1) findings raised that round — P2s appear in the ledger but are never counted here.

| 轮次 | 范围 | 报出 | 处置 | 剩余 |
|---|---|---|---|---|
| R1 | qa | 2 | fixed 1 / rejected 1 / resolved 0 | 0 |
| R2 | qa | 0 | fixed 0 / rejected 0 / resolved 0 | 0 |
| **合计** | qa | 2 | 2 | 0 |

## Environmental failures (QA-declared, never blocking)

- qa-env-r1-1: flaky DNS in the sandbox (evidence: curl: (6))

## Deliver diff summary (cumulative vs the signed plan baseline)

Committed paths (2):
- `src/widget.py`
- `tests/test_widget.py`

Uncommitted worktree paths (1) — QA reports / engine sidecars stay uncommitted by design:
- `docs/qa-reports/r1.md`
