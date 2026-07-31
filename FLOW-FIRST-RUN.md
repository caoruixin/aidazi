# FLOW-FIRST-RUN — your first flow-mode run (experimental)

> Flow mode is the charter-explicit opt-in 4-role chain:
> **plan → adversarial plan-review → 👤 plan signoff → deliver → QA/triage
> loop → 👤 ship signoff**. Governance: `governance/flow-governance.md` ·
> process: `process/flow-loop.md` · engine: `engine-kit/flow/`.
> The legacy 5-role chain is untouched — a charter without
> `orchestration_mode: flow` behaves byte-identically (see `FIRST-LOOP.md`
> for that path).

## 0. What you need

- The aidazi framework checkout (this repo, or vendored as `aidazi/` in an
  adopter repo — author the flow charter manually from the template, or
  bootstrap with `adopter_init.py` — orchestration mode `flow`).
- A **git repo** to deliver into (the flow engine refuses a non-git target;
  gitignore `.orchestrator/` there — the run home is machine-owned evidence).
- A requirement document (any markdown file — it gets snapshotted; later
  edits to the source never reach a running flow).
- Two DIFFERENT harness+model pairs for author vs judge roles (e.g.
  plan/deliver = claude_code, plan_review/qa = codex). Sameness is a
  validation ERROR — independence is structural, not advisory.
- Real spawns are env-gated: `AIDAZI_ALLOW_REAL_ADAPTER=1` plus `--allow-real`.
  Without them everything runs against mock adapters (offline, fail-closed).

**Exit codes** (every command below): `0` done · `1` error · `2` invalid
charter/state · `10` PAUSED at a checkpoint (resolve, then resume) · `11`
ended by a human decision (abort / no_ship).

## 1. Author the flow charter

Copy the template and edit:

```bash
cp aidazi/templates/flow/mission-charter.flow.yaml ./charter.flow.yaml
```

(Alternatively, `engine-kit/tools/adopter_init.py` scaffolds a complete flow
adopter — charter included, validator-green — from an answers file with
`"orchestration_mode": "flow"` or the interactive mode question.)

You MUST get right (the validator refuses otherwise):

- `orchestration_mode: flow` — the one and only opt-in switch.
- `tooling.{plan, plan_review, deliver, qa, eval}` — exactly these; legacy
  keys (dev/review/acceptance…) are errors in a flow charter.
- Independence: `plan_review` vs `plan`, and `qa` vs `deliver` — different
  harness AND model, both declared.
- `plan`/`plan_review` sandbox: `read_only` (pinned).
- `tooling.qa.write_allowlist` (non-empty, no `**`) + `tooling.qa.do_not_touch`
  (your functional-code surface; must not intersect the allowlist).
- `tooling.deliver.tools` — a claude_code-backed WRITER role needs an
  explicit tool grant (`[Bash, Read, Edit, Write, Glob, Grep]` in the
  template): headless claude_code auto-denies Bash without one, so the
  deliverer could not run gates or commit — the engine REFUSES an empty
  grant fail-closed before spending a session.
- `tooling.eval.cmd` — the deterministic gate the ENGINE runs after deliver
  and after every triage fix. CWD is the artifacts dir, so repo-anchored
  commands start with `cd "$EVAL_REPO_DIR"`. It must NOT read the QA
  allowlist directories (flow-governance §8), and it should not write
  byproducts into the repo — for python, prefix `PYTHONDONTWRITEBYTECODE=1`
  or gitignore `__pycache__/` in the target repo (the engine auto-cleans
  NEW untracked eval byproducts with an audit event, and hard-fails with
  honest attribution if the eval command modifies tracked content).

Validate:

```bash
python aidazi/engine-kit/validators/charter_validator.py charter.flow.yaml
```

## 2. Fresh start → mission_start (rc10)

```bash
python aidazi/engine-kit/flow/cli.py \
  --charter charter.flow.yaml --repo-dir . \
  --requirement docs/my-requirement.md --flow-id my-first-flow
# → flow: PAUSED at checkpoint 'mission_start' … rc=10
```

The engine snapshotted your requirement into
`.orchestrator/flow/my-first-flow/requirement.snapshot.md` and paused at the
first mandatory checkpoint. Every human resolution is ONE
`flow-checkpoint-decision` JSON file (`schemas/flow/flow-checkpoint-decision.schema.json`),
digest-bound to the live pause (copy `flow_id` / `checkpoint_id` /
`checkpoint_digest` from the checkpoint markdown under
`.orchestrator/flow/my-first-flow/checkpoints/`). To proceed:

```json
{"schema": "flow-checkpoint-decision@1", "flow_id": "my-first-flow",
 "checkpoint_id": "mission_start", "checkpoint_digest": "<from the pause>",
 "action": {"kind": "proceed"}, "signer": "you", "signed_at": "<iso8601>", 
 "decision_digest": "<computed — see the checkpoint body for the recipe>"}
```

```bash
python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml --repo-dir . \
  --flow-id my-first-flow --decision proceed.json --allow-real
```

## 3. Plan rounds → plan signoff (👤 gate 1)

The engine now loops plan ↔ plan-review by itself (fresh sessions,
self-contained prompts, the round ledger carries state between rounds). You
touch nothing until it pauses:

- `plan_signoff` (rc10) — review PASSed (engine-derived blocking 0). Read the
  signed candidate at `docs/plans/my-first-flow/PLAN.md`, then sign + resume:

  ```bash
  python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml \
    --repo-dir . --flow-id my-first-flow --sign-plan --signer you
  python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml \
    --repo-dir . --flow-id my-first-flow --resume --allow-real
  ```

  Signing freezes the plan (sha-bound digest); the resume path re-verifies
  freshness and unlocks deliver. Post-sign drift fails closed — but the
  recovery differs by input: PLAN bytes / requirement snapshot / skill-grant
  drift pauses back at THIS gate for a re-sign; a post-sign CHARTER edit is
  TERMINAL in v1 — resume refuses any charter content change outright (no
  re-signable route; restart as a fresh flow). A signed charter-amendment
  channel (delta-chain style) is an explicit v2 follow-up
  (`process/flow-loop.md` §4.2 honest behaviors).
- `plan_review_nonconvergence` (rc10) — threshold (default 8) / a P0
  surviving 3 rounds / dry-stop. Decision actions: `rearm` (more rounds),
  `re_scope` (your written guidance is projected into the next plan spawn),
  or `abort`.

## 4. Deliver (scope gate + eval gate)

On resume after gate 1 the engine audit-commits the PLAN doc, records the
pre-deliver baseline, and dispatches the ONE deliver session that implements
the whole signed plan. It can pause at:

- `scope_deviation` (rc10) — the mechanical guard found the diff touching the
  plan's `do_not_touch` (actions: `revert_and_resume` / `abort`; v1 has no
  ingestible `extend_scope`).
- `forbidden_list_redline` (rc10) — a protected Tier-0 surface was touched
  (framework mandatory surfaces or flow artifacts). Revert or abort ONLY.
- `deliver_gate_hard_fail` (rc10) — `tooling.eval.cmd` failed twice (one
  bounded retry with the real failure tail), or a spawn hard-faulted.
  Actions: `retry` / `re_scope` / `abort`.

Green path: deliver commits its work (`feat(<scope>): …`), the eval gate
passes, the QA round-1 baseline is captured.

## 5. QA / triage loop (≤ 3 rounds by default)

Each round: QA (different model, write-confined to your charter allowlist +
the engine report dir) verifies by execution against the signed plan →
findings with executed repros → the deliverer triages EVERY open blocking
finding (accept + fix in one `fix(scope): 闭合 qa 评审 R<n> 的 N×P0+M×P1`
commit, or reject with written rationale) → eval gate → next round. Possible
pauses:

- `qa_allowlist_violation` (rc10) — QA wrote (or committed) outside the
  allowlist; the round's verdict is quarantined. Actions: `revert_and_resume`
  / `extend_allowlist` (a signed delta carrying the FULL new allowlist —
  note: appending a delta invalidates any already-authored ship decision) /
  `abort`.
- `qa_triage_deadlock` (rc10) — QA re-raised a rejected finding. Action:
  `arbitrate` per finding id (`fix_required` | `rejection_upheld`).
- `qa_round_cap_exceeded` (rc10) — cap hit with open blocking findings.
  Action: `grant_rounds` (1..3, written rationale) / `abort`.

## 6. Ship signoff (👤 gate 2) → done

When a QA round ends with 0 open blocking findings the engine writes
`docs/plans/my-first-flow/RESULTS.md` (regression matrix + the engine-ledger
round-arithmetic table + environmental failures + diff summary) and pauses at
`flow_ship_signoff` (rc10). Review RESULTS + the diff, then:

```bash
python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml \
  --repo-dir . --flow-id my-first-flow --sign-ship --signer you
# → flow: DONE — shipped.  rc=0
```

`--sign-ship` authors the five-binding ship decision from LIVE state
(signoff-chain head + final head oid/ref + PLAN sha + ledger digest + RESULTS
sha), ingests it three-phase, and finishes in `done`. It refuses a dirty
worktree (except QA's allowlisted artifacts + RESULTS.md). Declining is a
`no_ship` decision (rc11, rationale recorded). v1 never auto-ships.

## 7. Any-time operations

```bash
# where am I? (state + open checkpoint)
cat .orchestrator/flow/my-first-flow/state.json | python -m json.tool | head -30

# resume after any pause was resolved out-of-band
python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml --repo-dir . \
  --flow-id my-first-flow --resume --allow-real

# ingest a decision file, then keep driving
python aidazi/engine-kit/flow/cli.py --charter charter.flow.yaml --repo-dir . \
  --flow-id my-first-flow --decision answer.json --allow-real
```

Honest limits to know before you rely on it: `budget_exceeded` is terminal in
v1 (restart fresh under a larger budget); QA shares the deliver worktree
(covered by the allowlist gate + double HEAD assertion + gate 2); prose-level
scope drift is QA's + your judgment at gate 2 — the mechanical guard covers
paths, not intent. Full list: `governance/flow-governance.md` §8.

## 8. Offline dry-run + real canary

- Offline (no API, mock adapters): the engine test
  `engine-kit/flow/tests/test_flow_cli.py::OfflineMilestoneTests` drives the
  whole 10-state machine including both human gates, a violation path, and
  an escalation path — a good executable spec of everything above.
- A real, env-gated canary recipe (billable) lives at
  `examples/flow-canary/README.md`.
