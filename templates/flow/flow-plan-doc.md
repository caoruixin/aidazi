---
title: Flow plan document — 11-section skeleton (template)
doc_tier: template
doc_category: live
status: current
implementation_status: implemented
source_of_truth: this file (skeleton); engine-kit/flow/prompts.py PLAN_SECTIONS (the prompt-side contract)
last_reviewed: 2026-07-31
review_cadence: every flow-orchestration cluster
load_discipline: by-role
size_target: 8KB
notes: >
  SYNC OBLIGATION: the 11 section titles below MIRROR
  engine-kit/flow/prompts.py::PLAN_SECTIONS byte-for-byte (a drift-guard test
  pins the equality). Change both together. The Flow Plan Agent writes the
  plan against this skeleton and RETURNS it as flow-plan-verdict
  plan_markdown; the ENGINE materializes docs/plans/<flow_id>/PLAN.md.
---

# Flow plan document — the yusi 11-section skeleton

The plan is the flow's requirements document: the reviewer judges it, a human
signs it, the Flow Deliver Agent (Implementer) implements exactly it, QA
verifies against it. Every section present, in order; body language follows
the task's working language (EN headings stay verbatim — they are the
contract).

## 1. Root cause / problem statement (why this work exists)

<!-- zh: 根因/问题陈述 — 为什么要做这件事；现状的痛点与证据。 -->

## 2. Review dispositions (per-round finding responses; empty in round 1)

<!-- zh: 评审处置 — 每轮 plan-review findings 的逐条回应（finding id → 处置）；
     round 1 留空骨架。引擎会核对每个 open finding 都有回应。 -->

## 3. Locked decisions (append-only — never overturned silently)

<!-- zh: 已定档决策 — 只增不改；被评审推翻时在本节显式记录 finding id + 理由，
     绝不静默改写历史。 -->

## 4. Reuse-don't-rebuild table (existing components consumed as-is)

<!-- zh: 复用不重造表 — | 组件 | 用途 | 为什么原样复用 |。 -->

## 5. Scope gates with preconditions (what unlocks each stage)

<!-- zh: 分期前置 — 每个阶段的解锁条件；scope.do_not_touch 在这里论证
    （它会被引擎机械强制于 deliver 全 diff）。 -->

## 6. Implementation spec (exact files, symbols, behavior)

<!-- zh: 实现规格 — 精确到文件/符号/行为，executable as written；
     deliver agent 按本节一次性实现。 -->

## 7. Test plan (what proves each behavior; hermetic-first)

<!-- zh: 测试计划 — 每个行为的证明方式；hermetic 优先，live smoke 单次有界。 -->

## 8. Acceptance results (round arithmetic table — ENGINE-backfilled later; leave the skeleton)

<!-- zh: 验收结果 — 轮次算术表由引擎在 RESULTS.md 中生成（flow-loop.md §13）；
     计划里只留骨架，ship 后可选 `docs: 回填 §8/§9`。 -->

## 9. Re-review entry points (where a re-reviewer starts)

<!-- zh: 复核入口 — 再评审者从哪里开始看（关键文件/关键断言/关键测试）。 -->

## 10. Known-not-done (honest non-goals; QA judges against these)

<!-- zh: 已知未做 — 诚实的非目标清单；与 verdict 的
     scope.deliberately_not_delivered 一致，QA 不把签署的非目标当缺陷。 -->

## 11. v1 appendix (deferred work, open risks)

<!-- zh: v1 附录 — 递延项与开放风险。 -->

---

Usage: the Flow Plan Agent does NOT copy this file into the repo — it returns
the full plan as `plan_markdown` in its verdict and the engine writes
`docs/plans/<flow_id>/PLAN.md` (+ `PLAN.vN.md` history). Signing freezes the
document until the flow ends (flow-loop.md §6).
