# aidazi flow 模式：新 4-agent 编排引擎（plan → plan-review → 人签 → deliver → qa 循环 → 人签 ship）

> 状态：v4 终版（R1 6P0+8P1+4P2、R2 5P0+8P1+3P2、R3 5P0+3P1 **全部采纳折入**；3 轮 cap 已满，处置记录见 §8）。
> 评审门：codex gpt-5.6-sol / xhigh / read-only；修 agreed P0/P1，≤3 轮（用户约定）。人类批准执行：2026-07-30。
>
> **基线注记**：计划内 file:line 引用核实于 `b436943`；本分支实际基于 `origin/main` = `14de794`（PR #20，仅 README/文档 reconciliation 修复，不影响引用的代码行号）。原"唯一预存红 test_alwaysload_doc_reconciliation"已随 PR #20 修复——**验收基线更新为 suite 全绿**。
> 本文档 = 本次交付的权威需求书与验收基准（各 cluster 实现/验证 agent 以此为唯一 spec）。

## 1. Context（为什么做）

现有 5-agent 模型（research/deliver/dev/review/acceptance）把一次人类需求强拆为多个 milestone × sub-sprint（campaign 两段式 decompose，上限 12×8/60）。在 coding agent 已能处理长程任务的今天，这种拆分是历史包袱：增加编排开销、割裂上下文，却不再换来能力上的必要性。

用户已在 `~/projects/yusi-agent` 用**手工编排**验证了一个更精简的模式并稳定交付了 10+ 个 feature：plan agent 出专业方案 → Codex 对抗式评审方案循环至 PASS → 人签 → 单一 deliver agent 一次性实现整份 plan → 独立 QA agent（不同模型）端到端验证、P0/P1 反馈修复循环至清零 → 人签 ship。手工流程的全部状态（轮次历史、已修复清单、out-of-scope、环境坑）今天靠人每轮重贴 400-1100 行 prompt——**这正是框架应接管的**。

本计划在新 branch 上把该模式产品化为独立 flow 引擎；旧 5-agent 模型原样保留在 main，两模式并存做 A/B，验证优于旧版后再推广。

## 2. 已定档决策（用户 2026-07-30 确认）

1. **独立新引擎** `engine-kit/flow/`：小型状态机 import 复用纯组件；`driver.py`/`campaign.py` 一行不动；`run_loop.py` 仅允许**一处显式豁免**（R2 P1-4 + R3 P1-1 修正）：一个共享拒绝 helper，在**全部三个公共执行入口**（`run_campaign_entry` :814 / 单循环 `run_loop` :1257 / `run_requirement_entry` :1657）顶部无条件调用（含注入 adapter 的编程路径，合计 ~15 行）——mock 路径不走 validator，单点守卫拦不全。flow charter 早退拒绝；legacy charter 行为对三个入口 + CLI dispatch 各配 golden 证明不变。
2. **新角色卡 + 治理修正案**：4 张新角色卡 + flow 治理规范 + charter_validator 按 `orchestration_mode` 分派 checkpoint 集 + kernel inventory 增量重提取。**（R3 P0-1 修正落地方式：v1 不改 canonical constitution——宪法把 5 角色链定为 universal 且角色链变更=v5-major；flow 治理独立成篇 `governance/flow-governance.md`（experimental、opt-in），不进 §7.0 hard registry；推广时才做 v5 并入。治理修正案的实质内容不变，只是承载文件变了。）
3. **人类介入点**：plan-review PASS 后**人签 plan** 才进 deliver；QA P0/P1 由 deliver **自动 triage**（未采纳须书面理由入账，QA 次轮不认同即 deadlock 升级）；QA 循环 cap 3 轮，超轮或 agreed-P0 未清升级人工；交付收口 `flow_ship_signoff` 由人 ship（v1 不做自动 ship）。
4. **计划评审门**（本计划自身）：codex gpt-5.6-sol xhigh read-only，修 agreed P0/P1，≤3 轮。

## 3. 事实依据（探索结论压缩）

**yusi-agent 手工范式（新模式的事实标准）**：plan 文档 11 节骨架（根因→评审处置→已定档决策→复用不重造表→分期前置→实现规格→测试计划→验收结果含轮次算术表→复核入口→已知未做→v1 附录）；plan-review 严格输出 `## Findings [P0|P1|P2]...## Verdict VERDICT: PASS/FAIL (N P0, M P1)`，循环至 PASS（观测最多 6 轮）；全仓统一严重度口径（P0=数据错误/安全/契约破坏/功能不可用；P1=明确行为缺陷或误导用户；P2 另列不混级）；QA 独立性=不同模型+隔离栈+plan 即需求书+只报实际验证过的+误报也要写+功能代码只报不修+写文件 allowlist+变异验证；每轮一个 `fix(scope): 闭合 <reviewer> 评审 R<n> 的 N×P0+M×P1` commit；QA/impl-review 循环 halt = agreed P0/P1==0，默认 3 轮 cap，超轮需书面理由。

**旧引擎耦合**：driver.py 6388 行 god class（306 处 subsprint）、campaign.py 5551 行（878 处 milestone）、`RunState.subsprint_id` 必填全链路 path 派生——不动它们，绕开。

**可复用组件**（新引擎直接 import）：
| 组件 | 用途 |
|---|---|
| `orchestrator/loop_controller.py`（324L 纯函数，`decide()` :255，0 耦合） | 两个循环的终止内核（dry-stop/严重度/max-rounds/budget）；轮次边界语义见 §4.2 QA cap 映射 |
| `adapters/` 全家（base.py `spawn()->dict` 契约、AdapterError→gate_hard_fail、prompt-via-stdin、monitor.py + 4 个 stream-lease probe） | 全部 LLM spawn 边界，防 codex 静默推理误杀 |
| `audit/audit_log.py`（hash 链、event type 自由串）+ driver `_write_transcript` 惯用法（~:858，抄 ~40 行） | 证据脊柱：账本 + 全量 prompt/output 转录 |
| `effective_role_config.py`（resolve_role_config 单一合并点、skill_prompt_block） | skill 挂载与 hash（接线改造见 §5.3-bis） |
| `quickfix/guard.py` `check()` :105 + globmatch | QA 写允许清单 post-hoc fail-closed 闸（按轮基线，见 §4.4） |
| campaign signoff 惯用法（compute_signed_scope_hash :4772 / stamp :4853 / status :5062，抄机制不 import） | plan 人签 + ship 人签 |
| `e2e_stage.py` 中的纯 helper（`sha256_obj`/`sha256_file`/`artifact_manifest_hash`/`dir_complete_and_hashes_ok`；`build_manifest` 经 `write_checklist_results` 写文件，归类 I/O helper 而非纯函数；该模块整体**并非**全纯，只挑纯函数用） | QA 证据 manifest（ExternalTestRunnerExecutor 留 v2） |

已核实：charter `tooling` 恰 7 键、`required` 含 6 个 legacy 键、`additionalProperties:false`（顶层同）、无 `orchestration_mode`；`MANDATORY_CHECKPOINTS` tuple 在 charter_validator.py:250；registry `role_defaults` 5 键且 `skill-catalog.schema.json` 只允许这 5 键；kernel_equivalence `ALLOWED_ROLES`:53 / `REQUIRED_ANCHORS`:66 / `EXPECTED_MIN_ROWS`:94，enforcement-ref 前缀文法只认 `driver|validator|adapter|campaign|schema|role-card`；现有 kernel 覆盖基线 = **74 行**（33+41，`_kernel_coverage.yaml` source_files 语义下全量映射）。

## 4. flow 引擎设计（engine-kit/flow/，目标 <3000 行，模块估算合计 ~2900）

### 4.1 包布局
```
engine-kit/flow/
├── state.py        (~340)  状态常量 + FlowState dataclass + 原子持久化(tmp+os.replace) + FlowHardFail
│                           + InFlightOp 记录（attempt_id, role, **pre_spawn 工作区指纹** = HEAD + index +
│                           tracked 修改 + untracked 路径的 content-hash——仅比 HEAD 不够，见 §4.2 Resume）
│                           + DecisionJournal（validated/applied/consumed 三相，见 §4.4）
├── engine.py       (~650)  FlowEngine：dict-dispatch _drive()（非 if/elif）、_spawn（精简自 driver:1044-1223）、
│                           _write_transcript/_write_checkpoint（抄 driver :858/:901）、_audit、_check_budget、
│                           _assert_signoff_fresh()（每个签后 spawn/eval/终局转移前调用）、_consume_decision()
├── prompts.py      (~420)  6 种 spawn 投影（plan/plan_review/deliver/qa/triage + ship 摘要）+ severity_rubric_block
│                           + finding_id 稳定契约块
├── plan_loop.py    (~180)  plan↔plan-review 收敛循环（LoopState→decide() 映射）
├── qa_loop.py      (~320)  qa→triage 循环 + 按轮基线管理 + 证据 manifest 胶水 + triage 后 eval 门
├── ledger.py       (~200)  RoundLedger：轮次+findings 状态机(open/fixed/rejected/contested/resolved)
│                           + **引擎侧派生 blocking 计数**（不信模型自报标量）+ scope_manifest + env_fixtures
│                           + render_for_prompt()（接管人工重贴的状态）
├── signoff.py      (~200)  plan 签署 + ship 签署：scope hash/stamp/freshness（campaign 机制去 milestone 化）
│                           + 签署 delta（allowlist 扩展等人签变更）
├── skills_select.py(~120)  plan agent 自选 skills：闭集目录校验、cap 4、fail-closed、
│                           经 charter overlay → resolve_role_config 挂载
├── allowlist.py    (~140)  QA 写清单闸：按轮 baseline 捕获/刷新 + HEAD 一致性验证 + quickfix.guard.check
├── scope_guard.py  (~100)  deliver 范围机械闸：pre-deliver HEAD..post diff vs do_not_touch/protected globs
├── cli.py          (~270)  argparse 入口、build_flow_adapters(mock 默认)、--sign-plan/--sign-ship/--decision、
│                           exit codes(0/1/2/10/11)
└── tests/
engine-kit/scheduling/flow_run.py (~10)  薄 shim
```

### 4.2 状态机（10 态：idle + 7 个 pending + done + halted，全部幂等可 resume）
```
idle → plan_pending ↔ plan_review_pending → plan_signoff_pending(人签,rc10)
     → deliver_pending(scope 闸+eval 门+一次重试) → qa_pending ↔ triage_fix_pending(修后 eval 门)
     → ship_signoff_pending(人签,rc10) → done
任意态 --budget/cap/contested/hard-fail--> halted(checkpoint + halt_resume_state)
```
- **需求摄入（fresh start）**：需求文档快照进 run home（`requirement.snapshot.md` + sha256 入 state），后续一切投影/hash 只用快照——需求原文件中途变更不影响运行权威。
- **工作区基线/指纹的统一定义（R3 P0-2）**：所有 baseline 与 InFlightOp 指纹一律记录并验证 **`head_oid` + `symbolic_ref` 双元组**（外加 index/tracked/untracked 分量）——仅比 SHA 时，`git checkout --detach <baseline>` 或切到指向同一 OID 的别的分支都能通过断言，随后的 triage commit 会孤儿化或落错分支。detached HEAD 与 ref 变更一律拒绝；测试覆盖 detach 与 same-OID 换分支。
- **plan_pending**：spawn plan（R1 起草 / RN 带 ledger+最新 review verdict 修订）。plan agent 只读，verdict 携带 `plan_markdown`，**引擎**写 `docs/plans/<flow_id>/PLAN.md` + `PLAN.vN.md` 历史（签署 hash 精确、编辑检测精确）。**引擎在签署后、记录 pre-deliver HEAD 前，把 PLAN 文档做一个引擎署名的 audit commit**（否则引擎自己写的 untracked PLAN 会被 scope 闸误报为 deliver 违规、或使 clean-tree 基线失败——R2 P1-1）。**该 commit 必须隔离且可对账（R3 P0-5）**：commit 前断言工作区 clean-except-PLAN（任何非 PLAN 的 staged/unstaged/untracked 变更→hard fail，防止无关半成品被卷进引擎 commit 变成受信基线）；用隔离 index/精确路径集提交；提交后验证 commit parent 与 changed-path 集恰为 PLAN 文件；该 commit 经 effect journal 记录，崩溃后 resume 可对账（重复/搁浅皆可恢复）。
- **plan_review_pending**：spawn plan_review（codex read-only）。`decide()` 映射：ADVANCE→签署；CONTINUE→plan_pending（轮次+1）；dry-stop（2 轮无新 finding 仍 FAIL）→contested 升级 checkpoint。plan-review 默认无轮数上限，但 `plan_review_nonconvergence` checkpoint 在阈值（建议默认 8，§7.1 可调）或同一 P0 连续 3 轮存活时触发人裁（continue 重新武装/re-scope/abort）。**blocking 判定 = 引擎从 findings[] 逐条派生**（见 §4.4）。
- **plan_signoff_pending**：`plan_signoff_status()`=signed→deliver；否则 checkpoint + rc10。人 `--sign-plan` 后 `--resume`（resume 路径即 freshness 门）。签署 digest 覆盖 PLAN sha + requirement 快照 sha + charter hash + **每个签后角色（deliver/triage、qa）的 effective skill 配置 hash**（非单一 skill_set_hash）。
- **deliver_pending**：入口 `_assert_signoff_fresh()`。记录 pre-deliver HEAD → spawn deliver（workspace_write）实现整份 plan → **scope 闸**：`scope_guard` 对 pre-deliver..HEAD 全 diff（含 rename/submodule/untracked）机械核对 `do_not_touch` + protected globs，违规→`scope_deviation` checkpoint（在 eval/QA 之前）；prose 级 scope 偏离仍靠 QA+人（ship 签署时人可见 diff 摘要，诚实标注机械强制的边界）→ 引擎确定性跑 `tooling.eval.cmd`（F5）；失败→一次带失败尾巴的重 spawn（`eval_retry_used`）；再失败→`deliver_gate_hard_fail`。成功→捕获 QA round-1 baseline（clean HEAD，脏树=hard fail，逼 deliver 提交）→qa_pending。
- **qa_pending**：入口 `_assert_signoff_fresh()`；验证当前 HEAD == 本轮记录的 pre-QA HEAD（reset/divergence→hard fail）。spawn qa（codex 不同模型，workspace_write）。**QA spawn 返回后、消费 verdict 前，再次断言 `HEAD == round_baseline` 精确相等**——guard 只数 baseline..HEAD 的 commit，`git reset --hard <ancestor>` 会以 0 commit + clean tree 骗过它并抹掉交付内容（R2 P0-1）；测试覆盖 backward reset/detached HEAD/rewritten history。然后 allowlist 闸（对**本轮**基线）：违规→checkpoint（revert_and_resume/extend_allowlist(须签署 delta)/abort，verdict 隔离不 triage）；干净→写证据 manifest、ledger 记轮（**blocking 从 findings 派生并与自报标量比对，不一致=gate fail**）、判定：open blocking==0→ship_signoff_pending；有 blocking 且 `qa_round < 3`→triage；**`qa_round >= 3` 且仍有 open blocking→`qa_round_cap_exceeded` 升级（显式边界判定，不依赖 loop_controller 的 `fix_round > max` 语义；边界测试覆盖第 3 轮 FAIL 与第 3 轮 clean 两分支）**；dry-stop 且有 open blocking→`qa_triage_deadlock` 升级。
- **triage_fix_pending**：入口 `_assert_signoff_fresh()`。spawn deliver triage 模式（一个会话内 triage+修 accepted+commit `fix(scope): 闭合 qa 评审 R<n> 的 N×P0+M×P1`）。`apply_dispositions`；对未知 finding key 的 disposition = gate fail；**每个 open blocking id 必须有 disposition，缺失=gate fail**。→ **scope 闸（每次 triage/重试变更后都跑，非仅首次 deliver——R2 P0-3）**：核对本次操作 delta + 相对签署 plan 的累计 delta vs do_not_touch/protected globs，违规→scope_deviation → **triage 后 eval 门**：重跑 `tooling.eval.cmd`（同 deliver 语义：一次重试→hard fail），证据入账，失败禁止进入下一 QA 轮 → 刷新下一轮 QA baseline（新 clean HEAD）→ qa_round+1 → qa_pending。
- **ship_signoff_pending**：阻塞态（rc10）。生成 ship 摘要（RESULTS.md：回归矩阵/轮次算术表/环境性失败/deliver diff 摘要）。人 `--sign-ship` 产生 ship 变体的 `flow-checkpoint-decision`（必填 `effective_signoff_digest`（=delta 链头）+ final_head{oid,ref} + PLAN sha + ledger digest + RESULTS sha——只绑 HEAD/PLAN/ledger/RESULTS 而不绑权威链头时，权威 delta 后旧 ship 决定可被重放，R3 P0-3），引擎经 DecisionJournal 三相验证消费后 →done。ship 决定 no-ship→halted（记录理由）。
- **Resume 与变更型 spawn 的崩溃安全**：每次转移后存 state.json；spawn 前先写 `InFlightOp{attempt_id, role, pre_spawn 工作区指纹}` + bump `spawn_count` 落盘。指纹覆盖 **HEAD + index + tracked 修改 + untracked 路径**（content-hash）——仅比 HEAD 会把「未 commit 的脏半成品」误判为未动过而盲目重跑（R2 P0-2）。resume 时若存在未闭合 InFlightOp：**只读角色（plan/plan_review）安全重 spawn**；**变更型角色（deliver/triage/qa）**重算指纹，与 pre_spawn 指纹**任何**分量不一致→`inflight_recovery` checkpoint 交人裁（呈现指纹 diff 摘要），完全一致→重 spawn。`run(resume=True)` 拒绝 mode≠flow（双向守卫）+ 校验 audit 链头。

### 4.3 Schema（放 `schemas/flow/`，与治理层 G1 同落）
`flow-state` / `flow-plan-verdict`（plan_markdown、requested_skills、locked_decisions、scope{do_not_touch, deliberately_not_delivered}、responses_to_findings）/ `flow-plan-review-verdict`（源自 review-verdict：severity P0/P1/P2、evidence `^.+:\d+(-\d+)?$` 原样；**新增字段** `claim_verified`、`category`——现 schema 无此二字段，语义在 schema 描述中显式给出；去掉 layer/out_of_scope_review；模型自报 blocking_count 仅作比对） / `flow-deliver-verdict`（gates[]、e2e_smoke、commit_refs、known_not_done）/ `flow-qa-verdict`（finding+必填 repro、artifacts、investigated_false_positives、tests_added、environmental_failures）/ `flow-triage-verdict`（dispositions{accepted,rejected+rationale}、commit_ref）/ `flow-round-ledger` / `flow-plan-signoff` / **`flow-checkpoint-decision`**（**唯一的人裁决定摄入 schema，R3 P0-3 统一**：flow_id、checkpoint_id、checkpoint 实例 digest、decision digest、**discriminated 按 checkpoint 类型的 action payload**（oneOf：ship 变体必填 `effective_signoff_digest`+final_head{oid,ref}+plan_sha+ledger_digest+results_sha；allowlist 变体必填 delta 内容；revert 变体必填目标指纹；……）、signer、signed_at。**签署 delta 链任何追加都使先前已出具的 ship 决定失效**（digest 不再匹配），配重放测试。原 flow-ship-decision 不再是独立 schema，降为该 schema 的 ship payload 变体）。

### 4.4 关键机制
- **引擎侧派生计数（不信模型标量）**：plan-review 与 QA 的 blocking 判定一律 = 引擎数 findings[] 中 severity∈{P0,P1} 且 ledger 状态 open 的条目；verdict 自报 `blocking_count` 与派生值不一致 → gate fail；循环推进/收敛判定只用 ledger 派生值。
- **Checkpoint 决定摄入协议（三相 journal + effect journal，崩溃安全）**：所有人裁点（nonconvergence/allowlist/rescope/cap/deadlock/inflight_recovery/ship）统一走 `flow-checkpoint-decision`：CLI `--decision <file>` 摄入。「move 进 consumed/ 再转移」两步不原子——崩在中间会丢掉唯一可用的决定（R2 P0-5）。**DecisionJournal 三相**（journal 记录写在 state.json 内，随 os.replace 原子落盘）：`validated`（digest 校验通过，决定内容全文入 journal + audit）→ `applied`（状态转移与决定在同一次 state 持久化中生效）→ `consumed`（决定文件移入 `checkpoints/consumed/`，仅是清理，丢失可幂等重做）。**外部效应不在 os.replace 原子性之内（R3 P0-4）**：revert 工作区、allowlist/scope 权威变更、rescope 等动作涉及 git/文件系统/audit 变更，`applied` 一相盖不住。为每个带外部效应的 action 配 **effect journal 条目**：精确 payload + 前/后工作区指纹 + 幂等键；执行顺序 = 先记 effect intent → 执行效应 → 验证 post 指纹 → 才提交状态转移；resume 对半途效应按幂等键与指纹对账（未做→重做，已做→跳过，半做→`inflight_recovery`）。action payload 按 checkpoint 类型 discriminated（见 §4.3），不用泛化 action 字符串（campaign-decision schema 的既有纪律）。crash 测试覆盖每相边界 + 每个外部效应的两侧。checkpoint 文件本身仍是人类可读 markdown（沿用 driver :901 形状），决定走结构化文件。
- **Skill 自选（fail-closed + 角色相容性，R3 P1-3）**：plan verdict `requested_skills ⊆ 闭集目录`，未知 id 拒绝+入账+audit；**目录条目增加 `allowed_roles`/flow 角色相容性元数据，请求的 skill 必须与其将挂载的每个角色相容**（role-skill-model §4 禁止跨角色 gate skill：评审/QA 判官类 skill 不得挂给 plan/deliver，反之亦然），不相容→拒绝+入账；accepted（cap 4）经 charter overlay `skills: {"mode":"extend","items":[{"id":<sid>,"optional":true}]}`（**items 形状，optional 在 binding 上**——修正自 R1）→ resolve_role_config 挂载；grant 作用于后续 plan 修订 + deliver/triage（**不含 QA**——独立性）；per-role effective skill hash 进签署 digest，签后变更即 stale。跨 gate 请求配 fail-closed 测试。
- **QA 写清单（按轮）**：OS sandbox 无路径级 allowlist ⇒ post-hoc 闸：**每轮** QA spawn 前记录该轮 baseline（上一次 accepted triage commit 后的 clean HEAD；round-1 = deliver 后 clean HEAD）→ QA 后 `guard.check(repo, round_baseline, compile_globs(charter.tooling.qa.write_allowlist + 引擎注入的报告目录 glob), 真实 ProtectedSurfaces（复用 quickfix 政策文件 + flow 附加：签署 PLAN、ledger、signoff、state 目录）)`——staged/unstaged/untracked/rename/symlink/gitlink/unexpected-commit 全覆盖 fail-closed。已知盲区（诚实声明）：`.gitignore` 内路径不可见——validator 要求 allowlist 与功能目录不相交、QA 产物一律落报告目录；QA 在共享工作树而非隔离 worktree 运行是 v1 取舍（v2 可升级 worktree 隔离），风险由「不同模型+allowlist 闸+ship 人签」纵深覆盖。charter 无 allowlist 则拒绝 spawn QA。引擎只在人类明示决定后才 revert，绝不静默。
- **独立性硬检（与 F#4 一致）**：effective harness（`harness`，缺省回退 `agent_kind`——沿 charter_validator :1066 语义）相同 **或** model 相同 **或** 任一字段缺失（独立性不可证）→ **ERROR**；`plan_review` vs `plan` 同规则。无软化 WARN 档（消除 R1 指出的宪法-validator 矛盾）。
- **签署与 freshness（含 delta 链）**：基础 `signed_scope_hash = sha256(canonical_json({flow_id, plan_doc_sha256, requirement_snapshot_sha256, charter_hash, effective_skill_hash_by_role}))`。allowlist 扩展等人裁变更走**有序 delta 链**：每个 delta 绑定前一 digest（`delta_n.prev = digest_{n-1}`），**effective signoff digest = 链头**，且 delta 内容（如 effective allowlist 全量）进入 freshness 基底——否则 `_assert_signoff_fresh()` 无法认证扩权后的权威（R2 P0-4）。**每个签后 spawn/eval/终局转移前** `_assert_signoff_fresh()` 现场重算比对（沿 campaign :5062 惯例），任何漂移→stale→checkpoint；**ship 决定绑定同一 effective digest**（非仅基础 digest）。签署即冻结 PLAN.md 至 flow 结束；运行期结果写 `RESULTS.md` sidecar；ship 后允许一次 `docs: 回填 §8/§9` 合并（引擎外、可选）。
- **Mock 全覆盖**：build_flow_adapters 默认 MockAdapter，多轮 canned verdicts 按 `(role, call_index)`，整机离线可测。

## 5. 治理层设计

### 5.1 角色卡（`role-cards/flow/`，4 张，标准 front-matter）
命名防撞（宪法 §3.4#5 规定旧 Deliver 不写代码，flow 实现者必须区分命名）：
| 文件 | 显示名 | charter 键 | 内部 role 串（=registry/load_sizer 键） |
|---|---|---|---|
| plan-agent.md | Flow Plan Agent | tooling.plan | `flow_plan` |
| plan-review-agent.md | Flow Plan-Review Agent | tooling.plan_review | `flow_plan_review` |
| flow-deliver-agent.md | Flow Deliver Agent (Implementer) | tooling.deliver | `flow_deliver` |
| qa-agent.md | Flow QA Agent | tooling.qa | `flow_qa` |

每张卡：mission / 冷启动加载清单（always-load 三件套 + 本卡 + compact prompt + 必要模板，刻意小）/ 输入输出（verdict schema 指针）/ 边界 MUST-NOT（qa 永不改功能代码；plan_review 只判 plan；deliver 不越签署范围、不改 QA 报告、拒绝须书面理由；plan 不实现、不推翻已定档决策）/ skill defaults（flow_plan: [writing-plans, brainstorming, architecture-decision-records]；flow_plan_review: [code-review-excellence]；flow_deliver: [test-driven-development]；flow_qa: [advanced-evaluation]）。

### 5.2 flow 治理规范（v1 **不动 canonical constitution**——R3 P0-1 定案）
宪法把 5 角色链定为 universal（constitution.md :288/:368/:560）且角色链变更明文归类 v5-major（:619）——"experimental §13 塞进 v4 宪法"仍然是角色链契约变更，站不住。v1 落地方式：
- **新独立文档 `governance/flow-governance.md`**（doc_tier: governance，experimental 状态显式标注，on-demand 加载——**不进 always-load，不动 constitution-core，原 §7.2 kernel 体积风险随之消失**）：承载原 §13 全部实质内容——4 角色与 surface、flow gate 1/2、角色边界不变量 F#1-F#6、9 个 flow MANDATORY_CHECKPOINTS、严重度口径、flow 反模式、与宪法的关系声明（*flow 是 charter 显式 opt-in（`orchestration_mode: flow` + `orchestration_flow_mode` capability）的 experimental 替代链，其治理由本文件与 charter_validator 模式分派强制；5 角色链仍是 v4 宪法的唯一 universal 链；本文件并入宪法（成为 §13）+ 进 §7.0 hard registry = v5-major 推广事件，届时按版本契约出迁移指南*）。
- **强制力来源**：charter_validator 模式分派（flow checkpoint 集、独立性、allowlist 形状等 ERROR 级检查）+ flow 引擎运行时（不变量的机器强制）+ kernel inventory 行（enforcement-ref 指向 validator/flow 符号）。不依赖宪法文本。
- **constitution.md / constitution-core.md 在本计划内零字节改动**（`_sources.yaml` 的 constitution 条目不重哈希；kernel-coverage 门的现有 74 行映射完全不动）。
- **flow-governance.md 内容骨架——角色边界不变量 F#1-F#6**（flow 模式内 hard）：F#1 fresh session+自包含 prompt、跨角色只经 repo 文档传递；F#2 plan-review 只读+异模型+只判 plan+严格文法+不重提已解决项；F#3 deliver 签后才动、签署 plan 即唯一 scope envelope、`do_not_touch`+protected globs 由引擎对全 diff 机械强制、越界→scope_deviation HALT；F#4 QA effective-harness 与 model 双异（validator ERROR 级强制）、只写 allowlist 内、永不改功能代码、只报执行验证过的；F#5 deliver 是唯一 triage 作者、拒绝须书面理由、QA 次轮不认同→deadlock 升级、不得改 QA 所写内容；F#6 传递继承（语义同宪法 §3.4#6，独立表述不引用改写宪法）。
- **flow MANDATORY_CHECKPOINTS（9 个）**：`mission_start`(复用；触发=flow charter+需求快照就绪、首个 spawn 前) / `plan_review_nonconvergence`(阈值默认 8 或同一 P0 连续 3 轮) / `plan_signoff` / `scope_deviation`(复用；触发=scope_guard 命中或角色自报越界) / `forbidden_list_redline`(复用；触发=角色输出/引擎检测触及 Tier-0 面) / `deliver_gate_hard_fail` / `qa_triage_deadlock` / `qa_round_cap_exceeded` / `flow_ship_signoff`。**全部 9 个的 trigger/action/resume 映射在 Cluster A 之前 canonical 化**（每个 mandatory checkpoint 触发即 fire——`mission_start`/`forbidden_list_redline` 的可执行触发不能悬空，R2 P1-6），每个配一条运行时测试。同样的 4 种 bypass 形态禁止，validator 拒启。（allowlist/independence/ledger 完整性是**不变量**非 checkpoint；`inflight_recovery` 是引擎运行时 checkpoint，非 charter 声明项。）
- **严重度口径**（canonical 于 flow-governance.md，plan-review 与 QA 共用）；**flow 反模式**一节（不动宪法 §10）。
- **kernel inventory 顺序（踩坑规约：re-review 后才刷 sha256）**：写 flow-governance.md → 新增 `08-flow-governance.yaml` / `09-flow-loop.yaml` / `10-role-cards-flow.yaml`（**三者都不进 `_kernel_coverage.yaml` source_files**——coverage 门只覆盖 constitution 系文件，宪法零改动 ⇒ **现有 74 行映射与 coverage 门完全不动，零风险**）→ Codex 对抗评审 → 刷 `_sources.yaml`（+6 个新 source：flow-governance.md、flow-loop.md、4 张角色卡；**constitution 条目不重哈希**）→ kernel_equivalence 配置：`ALLOWED_ROLES` +4、`REQUIRED_ANCHORS` + 新 source 锚点、`EXPECTED_MIN_ROWS` + 08/09/10 下限、**enforcement-ref 文法新增 `flow:` 前缀 + grep 路由**（现文法只认 driver/validator/adapter/campaign/schema/role-card，flow 引擎符号无处安放；含正向解析与 stale-symbol 失败测试）→ 门全绿。**时序**：08/09/10 行中引用 flow 引擎符号的 enforcement-ref 只能在符号落地后写（G2 排在引擎 cluster D 之后即满足；期间用 `validator:`/`role-card:` 引用）。

### 5.3 Charter surface + validator 分派
- `mission-charter.schema.json`（+compact 镜像同步）：顶层可选 `orchestration_mode: {delivery, flow}`（**缺省=delivery=零行为变化**）；`tooling` 增 `plan/plan_review/qa` 键（同 role-tooling 形状）+ 角色专属字段（`plan_review.nonconvergence_review_threshold`≥1 默认 8、`qa.write_allowlist` minItems 1、`qa.do_not_touch`、`qa.loop.max_rounds` 1..3 默认 3）。**结构互斥（R1 修正 + R2 P1-2/P1-3 加固）**：discriminator 必须写成 `if: {required: ["orchestration_mode"], properties: {orchestration_mode: {const: "flow"}}}`——JSON Schema 里 `properties` 对缺席属性空真，不加 `required` 则无模式的 legacy charter 会落进 flow 分支；then → `tooling.required=[plan,plan_review,deliver,qa,eval]`（**flow 同样要求 `tooling.eval.cmd`**，deliver/triage 两级 eval 门依赖它）且 not-required 各 legacy 专属键；else → 现有 6 键 required + not-required flow 键。**mode-split 不止 tooling**：根 schema 现要求非空 `autonomy.approved_scope.subsprint_sequence`——flow 分支须免除该要求（flow 的 scope 权威=签署 PLAN，不得要求填假 sub-sprint 数据造成双重 scope 权威）；approved_scope 其余字段（layers_allowed/modules_in_scope/explicitly_out_of_scope）flow 下可选保留。golden 测试四态覆盖：缺省/显式 delivery/显式 flow/未知值。legacy runner 侧防护 = 结构互斥 + run_loop 入口守卫（见 §2 决策 1 豁免；现 run_loop 仅 allow_real 时跑 validator，mock 路径必须靠入口守卫拦截 flow charter——R2 P1-4）。
- `charter_validator.py`：`FLOW_MANDATORY_CHECKPOINTS` tuple + `CHECKPOINTS_BY_MODE` + `_orchestration_mode()`（未知值 fail-closed 取最严）；`_check_mandatory_checkpoints` 参数化复用（4 bypass 形态原样；OVERRIDDEN 全树键扫描天然模式无关）；`validate_semantics` 模式感知：共享检查不变、legacy-only 检查 flow 下跳过、flow-only 新增（tooling 互斥语义版/qa+plan_review 独立性 ERROR 级/allowlist 形状（非空、禁 `**`、与 do_not_touch 及功能目录不相交）/loop 边界/plan signoff required）。
- **§5.3-bis 角色接线改造清单（R1 修正 + R2 P1-5 补全：flow_* 角色名须全栈打通）**：新建**模式感知的角色描述注册表**（单一事实源：per-mode 角色集 + 每角色的 verdict/judgment 类别、默认 sandbox、structured-output 要求），供以下各处消费改造：`effective_role_config` flow 别名映射（charter 键 `plan/plan_review/deliver/qa` 在 flow 模式下规范化为 `flow_*`，tooling 查找按 charter 键、skills/registry 查找按 `flow_*`）；`charter_validator` 的固定角色元数据集（:239-242 verdict/judgment/read-only 集、:1043-1051 能力检查——否则 plan/plan_review/qa 逃过 structured-output 与默认 sandbox 校验）；`skill-catalog.schema.json` role_defaults 键枚举 +4；`skills_preflight.py` :366 固定 5 角色表改模式感知；`load_sizer` 除 `ROLE_COLD_START` 外的其余固定角色集合（:195 等）+4；`context_budget_report.py` :107 角色条目 +4；`model-registry.yaml` 若含按角色能力集则补 flow 角色。每处配 drift-guard 测试。
- `framework-capabilities.json` 增 `orchestration_flow_mode` capability——**注册移至引擎 cluster A 之后**（capability 须带可解析 `code_anchor`，G1 时 flow 符号尚不存在，修正自 R1 时序倒置）。

### 5.4 模板（`templates/flow/`）与流程文档
- `flow-plan-doc.md`（yusi 11 节骨架忠实移植；EN 标题+zh 注释，正文随任务工作语言）；`compact-plan-prompt.md`；`compact-plan-review-prompt.md`（R1 文法静态 + `<!-- PROJECTED: round_history -->` 轮次历史投影 + round-N 规则）；`compact-flow-deliver-prompt.md`（签署 plan 指针+sha、locked_decisions/do_not_touch/offline_gates 投影、ONE bounded live e2e、qa_round_context 投影）；`compact-qa-prompt.md`（plan 即需求书、真实命令+真实输出尾、`[P0|P1] file:line — issue — why — fix`、误报单列、变异验证、`NO P0/P1 ISSUES` 精确串；env_fixtures/allowlist/reverify_round_context 投影）；`flow-triage-ledger.md`（处置表+轮次算术表渲染形状）；`mission-charter.flow.yaml`（plan/deliver=claude_code，plan_review/qa=codex，QA allowlist 示例）。
- **新 `process/flow-loop.md`**（~20-24KB，on-demand，进 control-plane forbid list）：§4.3 为 9 个 flow checkpoint 的 canonical 定义之家（trigger/resolver/decision-action 语义，含 `flow-checkpoint-decision` 摄入协议）；§12 commit 规约；§13 轮次算术要求（收口时 §8.3 表强制、与 ledger 对账、超 cap 需书面理由）。明示不复述 delivery-loop.md。

### 5.5 外围更新
README/README.zh-CN 增 "Flow mode (experimental)"；新 `FLOW-FIRST-RUN.md`；AGENTS.md 模板 forbid += `aidazi/process/flow-loop.md` + `aidazi/governance/flow-governance.md`（role-cards/** 已覆盖新卡）；**control plane 接入（R2 P1-7 + R3 P1-2）**：`control-plane-state.schema.json` 的模式枚举（现仅 single_milestone/campaign）+ `orchestration_mode`/flow 字段、**`control-plane-intent.schema.json` 同步扩展**（现 topology 枚举只有 single-milestone/campaign :55、角色枚举只有 5 legacy 角色 :69——flow 请求/flow 角色激活无法落成 schema-valid intent；增 orchestration_mode 字段 + flow runner/角色目标，模式与拓扑不混淆）、`process/control-plane-routing.md` 增 flow 路由节（dispatch/resume/decision 走 flow CLI）、intent 处理 + 路由测试；ONBOARDING 只加一段说明（**adopter_init 改动推迟**，flow charter 先手工从模板起）；codebase-map/doc-responsibility-matrix/artifact-taxonomy 补行；context_budget baseline 治理性再生成（宪法不动，增量仅来自新文档角色表）；registry `role_defaults` += 4 键。

## 6. 实现路线

**第 0 步（批准后立即执行）：计划文档入库** —— 把本计划存为 repo 内正式文档 `docs/plans/flow-orchestration/PLAN.md`（含 §8 评审记录），在 worktree 分支上以 `docs:` commit 落盘（yusi 惯例：plan 文档是交付的权威需求书与验收基准）。

**工作区**：fresh worktree off origin/main（`b436943`）：`git worktree add ~/projects/aidazi-flow -b feat/flow-orchestration origin/main`（遵守用户既定规则）。真实 CLI 活动一律 env-gate（child env only）。

**执行模型（用户 2026-07-30 指定）**：
- 每个 cluster 由**专职实现 agent** 交付（以入库的 PLAN.md 为唯一需求书），随后**独立验证 agent** 核对该 cluster 的交付完整性（对照 PLAN 逐项核验 + 跑该 cluster 测试），再过 Codex 实现门（gpt-5.6-sol xhigh），三关全绿才进下一 cluster。
- 全部 cluster 完成后，派**专职 E2E 测试 subagent** 做端到端跟进验证：①离线 mock 全流程 dry-run（10 态状态机走通含两次人签暂停与全部升级路径）；②API 级真实 canary（env-gate `AIDAZI_ALLOW_REAL_ADAPTER=1`，样例 repo 走通 plan→plan-review→签→deliver→qa→ship 一轮）；③浏览器级验证（若样例交付物含 web 界面则用 Playwright/browser 走真实页面断言；否则以 flow 引擎自身产物——checkpoint md/RESULTS/审计链——的完整性校验替代并如实报告）。E2E agent 只报**实际验证过**的 P0/P1（含误报排除记录），不改功能代码。
- **P0/P1 修复循环**：E2E 报出的 P0/P1 由实现 agent triage+修复（未采纳须书面理由），修后 E2E agent 复验，循环直至 **0 P0/P1**（沿用本仓 3 轮 cap 惯例，超轮书面理由+升级人裁）。
- 全绿后：suite 全量回归 + push 分支 + 开 PR（人 merge）。

**Cluster 划分（每个过 Codex gpt-5.6-sol xhigh 评审门后再进下一个）**：
1. **G1 — charter/schema 面 + checkpoint 语义**：schema 增改（required 迁 else 分支 + `if.required` discriminator + flow 分支要求 eval + approved_scope mode-split + 互斥双向）、orchestration_mode、charter_validator 分派+flow 检查（独立性 ERROR 级）+ 角色描述注册表、run_loop **全部三个公共执行入口**的共享拒绝 helper（唯一豁免，三入口+CLI dispatch 各配 legacy golden）、control-plane forbid、`schemas/flow/*` 9 个 schema（checkpoint-decision 统一含 ship 变体、discriminated action payload）、flow charter 模板、§5.3-bis 接线改造（含 charter_validator 角色元数据集）、**`process/flow-loop.md` §4.3 提前落地：9 个 checkpoint 的 trigger/action/resume canonical 定义**（其余章节留 G3）；含 legacy-unchanged golden 证明。先落，给引擎以可验证的契约。
2. **A — 引擎底盘**：state.py（含 InFlightOp 工作区指纹 + DecisionJournal 三相）/engine.py(_spawn/转录/checkpoint/decision 摄入对账/audit/freshness)/cli.py 骨架 + crash-resume（含变更型 spawn 指纹恢复语义、journal 各相边界 crash 测试）测试；**capability 注册随本 cluster 落**（code_anchor 指向 FlowEngine）。
3. **B — plan 收敛+签署**：plan_loop/prompts(plan+plan-review)/ledger（引擎派生计数）/skills_select/signoff + golden prompt fixtures。验证点：需求→收敛→人签，全离线。
4. **C — deliver**：deliver handler + scope_guard + eval 门 + 重试/halt 路径。
5. **D — QA 循环**：qa_loop/allowlist（按轮基线）/triage（含 triage 后 eval 门）/ship_signoff + 全升级矩阵（cap 边界×2/contested/violation/deadlock/inflight_recovery）测试。
6. **G2 — flow-governance.md + kernel inventory**（严格按 5.2 顺序，Codex 对抗评审在刷 sha256 之前；排在 D 后使 `flow:` enforcement-ref 可解析；**constitution/constitution-core 零字节改动**）。
7. **G3+E — 角色卡/模板/流程文档/外围 + 硬化**：4 卡、flow-loop.md、6 个模板、09/10 inventory、registry/文档、drift-guards、离线全流程 dry-run、真实 canary 配方（env-gate）。

**测试**（unittest、hermetic、mock adapter、注入时钟，遵循仓库规约）：test_flow_state（round-trip/原子写/双向 resume 守卫/InFlightOp 指纹（oid+symbolic_ref+index+tracked+untracked）/DecisionJournal 三相 + effect journal）、test_flow_engine（mock 全流程含两次 rc10 人签暂停、crash-resume 幂等（只读重跑/变更型指纹比对含脏工作区分支/恢复 checkpoint）、journal 各相边界 + **每个外部效应两侧** crash 对账、AdapterError/schema-invalid→hard fail、注入时钟 budget halt、decision 摄入（digest 不符/重复消费/**delta 追加后旧 ship 决定重放拒绝**）、**9 个 mandatory checkpoint 每个一条运行时触发测试**）、test_plan_loop（6 轮收敛/ledger 折叠 golden/dry-stop contested/skill 拒绝+cap+挂载断言+**角色相容性 fail-closed（跨 gate skill 拒绝）**/PLAN.vN 物化+**引擎 commit 隔离：clean-except-PLAN 断言、changed-path 恰为 PLAN、混入无关 staged 变更→hard fail**/派生计数 vs 自报不一致 gate fail）、test_qa_loop（**cap 边界：第 3 轮 FAIL→checkpoint、第 3 轮 clean→ship**/accept→fix→scope 闸→eval→re-verify/拒绝→contested→deadlock/agreed-P0/未知 key 与缺失 disposition gate fail/P2 永不阻塞/按轮基线刷新/**post-QA 基线断言：backward reset、rewritten history、detached HEAD、same-OID 换分支**/manifest hash）、test_allowlist（真实临时 git repo：清单内过、tracked 编辑/untracked/unexpected-commit 违规、triage commit 后基线刷新不误报、HEAD divergence 拒绝、revert 决策路径）、test_scope_guard（do_not_touch 命中/rename/untracked/**triage 轮累计 delta**）、test_signoff（per-role skill hash 的 5+ 种 stale/**delta 链：绑定前 digest、effective allowlist 进基底、ship 绑定链头**/ship 决定绑定 final_head{oid,ref}）、test_prompts（6 投影 golden + 枚举 drift guards）、test_cli；validator 侧 test_charter_validator_flow + **三入口+CLI legacy golden** + 独立性矩阵（ERROR 级）+ 混合配置双向 fail + **discriminator 四态 golden（缺省/delivery/flow/未知）** + kernel flow-governance 行非空洞性 + `flow:` 前缀解析/stale 失败 + control-plane state+intent flow 路由。

**验收/A/B**：全套件绿（唯一预存红 test_alwaysload_doc_reconciliation 的红因不变即达标）；离线 mock 全流程 dry-run 绿；真实 canary（env-gate + `AIDAZI_ALLOW_REAL_ADAPTER=1`）在样例 repo 跑通 plan→签→deliver→qa 一轮→ship；A/B 对比文档（同一需求分别走 flow 与 campaign，比较 token/轮次/缺陷逃逸）。PR 走 GitHub origin，人 merge。

## 7. 风险与开放问题

1. **plan_markdown 过 verdict JSON 的体积**：大 plan 走 adapter last-message 捕获需早期真实 canary（Cluster B 后）；后备：plan agent 写引擎指定 scratch 路径（弱化只读纯度）。
2. **always-load 零增量（R3 P0-1 定案后）**：constitution/constitution-core 不动，flow-governance.md 为 on-demand——原 kernel 体积风险消除；context-budget baseline 仅因新文档角色表小幅再生成。
3. **plan-review 无上限 vs fail-closed**：以 `plan_review_nonconvergence`（默认 8，人裁重武装）调和；阈值默认值待用户确认。
4. **claude read_only 是 permission 级非 OS 级**：plan 角色只读是纵深防御非硬边界；引擎写全部工件已缓解。
5. **QA 共享工作树（非隔离 worktree）是 v1 取舍**：`.gitignore` 盲区 + 共栈干扰由「异模型+按轮 allowlist 闸+HEAD 一致性验证+ship 人签」纵深覆盖；v2 可升级 QA worktree 隔离。
6. **订阅制 harness 无 USD 上报**：wall-clock 是可靠上限，usd 对 codex 记 0（既有 charter 已有此告警）。
7. **单 flow 单 repo 假设**：并行 flow 超出 v1 范围。
8. **adopter_init 推迟**：flow charter 手工起，等 flow 验证后再进 bootstrap 向导。
9. **prose 级 scope 偏离无法完全机械化**：scope_guard 只强制 do_not_touch/protected globs；其余靠 QA 对照 plan + ship 人签时的 diff 摘要（诚实标注）。
10. **版本治理**：flow v1 = 宪法体系外的 experimental 独立治理文档（宪法零改动）；并入宪法 + 进 §7.0 hard registry + 推广为默认链 = v5-major 事件（迁移指南/模板/adoption-state 迁移届时另立项）。**残余张力（诚实声明）**：v4 宪法的 universal 表述与 experimental flow 并存期间，flow 仅凭 charter 显式 opt-in 运行——这是 experimental 的定义，不是对宪法的静默修改。
11. **run_loop 守卫豁免**：对"legacy 引擎不动"的唯一显式偏离（共享拒绝 helper，三个公共入口 ~15 行），由三入口+CLI legacy golden 测试兜底。

## 8. 计划评审记录

| 轮次 | Reviewer | 报出 | 处置 | 剩余 |
|---|---|---|---|---|
| R1 | codex gpt-5.6-sol xhigh (read-only) | 6×P0 + 8×P1 + 4×P2 | 全部采纳并折入 v2：QA 按轮基线+HEAD 验证+真实 ProtectedSurfaces（P0-1）；新增 ship_signoff_pending 态+ship-decision schema（P0-2）；InFlightOp+变更型 spawn 恢复协议（P0-3）；scope_guard 机械闸（P0-4）；引擎派生 blocking 计数（P0-5）；freshness 全边界+需求快照+per-role skill hash+签署 delta（P0-6）；QA cap 显式边界判定（P1-1）；§5.3-bis 全栈角色接线（P1-2）；required 迁 else 分支（P1-3）；独立性 ERROR 级统一（P1-4）；checkpoint-decision 摄入协议（P1-5）；triage 后 eval 门（P1-6）；capability 注册移 cluster A（P1-7）；`flow:` enforcement 前缀（P1-8）；74 行基线更正/行数目标/e2e_stage 纯度与新增字段标注/§7.0 例外枚举（P2×4） | 0 |
| R2 | codex gpt-5.6-sol xhigh (read-only) | 5×P0 + 8×P1 + 3×P2 | 全部采纳并折入 v3：post-QA `HEAD==round_baseline` 精确断言防 reset 骗闸（P0-1）；InFlightOp 升级为工作区指纹（HEAD+index+tracked+untracked）（P0-2）；scope 闸扩展到每次 triage/重试变更（P0-3）；签署 delta 链（绑定前 digest、effective allowlist 进 freshness 基底、ship 绑链头）（P0-4）；DecisionJournal 三相原子化+各相 crash 对账（P0-5）；PLAN 文档引擎 audit commit 先于 pre-deliver HEAD（P1-1）；discriminator 加 `if.required` 防空真（P1-2）；flow 分支要求 eval+approved_scope mode-split 免除 subsprint_sequence（P1-3）；run_loop 入口守卫作为唯一显式豁免（P1-4）；角色描述注册表覆盖 charter_validator 元数据集（P1-5）；9 checkpoint trigger/action/resume 提前到 G1 canonical 化+逐个运行时测试（P1-6）；control-plane schema/routing 接入 flow（P1-7）；v4-experimental 立场+推广=v5-major（P1-8）；状态数 10 更正/行数 ~2900 目标 <3000/build_manifest 归 I/O（P2×3） | 0 |
| R3（终轮，cap 满） | codex gpt-5.6-sol xhigh (read-only) | 5×P0 + 3×P1 + 0×P2 | 全部采纳并折入 v4：**flow 治理移出宪法**——独立 experimental `governance/flow-governance.md`，宪法/core 零字节改动，v5 并入才是推广事件（P0-1，附带消除 kernel 体积风险与 coverage 门风险）；基线/指纹升级为 `head_oid`+`symbolic_ref` 双元组、拒 detach 与 same-OID 换分支（P0-2）；ship 决定并入统一 checkpoint-decision、必绑 `effective_signoff_digest`、delta 追加使旧 ship 决定失效（P0-3）；外部效应 effect journal（payload+前后指纹+幂等键，效应两侧 crash 对账；action payload 按 checkpoint 类型 discriminated）（P0-4）；引擎 PLAN commit 隔离（clean-except-PLAN 断言+隔离 index+changed-path 验证+journal 对账）（P0-5）；共享拒绝 helper 覆盖 run_loop 全部三个公共入口含注入 adapter 路径（P1-1）；control-plane-intent schema 同步扩展（P1-2）；skill 目录 `allowed_roles` 角色相容性 fail-closed（P1-3） | 0 |

**轮次算术**：R1 报 14 P0/P1 → 全修；R2 报 13 → 全修；R3 报 8 → 全修。3 轮 cap 满，全部 agreed P0/P1 处置完毕、剩余 0；按约定收口（终版未再送 R4 复核——R3 修复的正确性由实现期各 cluster 的 Codex 实现门兜底复查）。
