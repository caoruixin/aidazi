#!/usr/bin/env python3
"""flow.prompts — pure, deterministic spawn-prompt projections
(flow-orchestration PLAN §4.1 prompts.py).

Cluster B ships the PLAN + PLAN-REVIEW projections; Cluster C adds the DELIVER
projection (``qa_round_context`` is the Cluster D triage re-entry surface —
same parameter, rendered context passed in); the qa / triage (+ ship summary)
projections land with Cluster D IN THIS MODULE — keep the same shape: one pure
``project_<role>_prompt(...) -> str`` per spawn kind plus shared single-source
blocks (severity rubric, finding-id stability contract).

Every function is a PURE ``str`` producer: no clock, no filesystem, no
randomness — the same inputs always render the same bytes (golden-tested under
``tests/fixtures/golden/``). The ENGINE reads files/state and passes content in.

Severity wording: ``governance/flow-governance.md`` §6 is the CANONICAL home of
the flow severity rubric (cluster G2); ``severity_rubric_block`` mirrors its
three P0/P1/P2 lines verbatim, and the drift guard in test_prompts parses the
doc and pins doc-vs-prompt equality (same literal, single source).
"""

from __future__ import annotations

from typing import Optional, Sequence

#: Mirrors effective_role_config.MAX_SIGNAL_SELECTED_SKILLS — the plan agent may
#: request at most this many skills from the closed catalog (PLAN §4.4).
MAX_PLAN_REQUESTED_SKILLS = 4

#: The yusi 11-section plan skeleton (PLAN §3/§5.4). The flow-plan-doc.md
#: template (cluster G3) will carry the same skeleton; this is the prompt-side
#: contract the plan agent writes against.
PLAN_SECTIONS: tuple[str, ...] = (
    "1. Root cause / problem statement (why this work exists)",
    "2. Review dispositions (per-round finding responses; empty in round 1)",
    "3. Locked decisions (append-only — never overturned silently)",
    "4. Reuse-don't-rebuild table (existing components consumed as-is)",
    "5. Scope gates with preconditions (what unlocks each stage)",
    "6. Implementation spec (exact files, symbols, behavior)",
    "7. Test plan (what proves each behavior; hermetic-first)",
    "8. Acceptance results (round arithmetic table — ENGINE-backfilled later; "
    "leave the skeleton)",
    "9. Re-review entry points (where a re-reviewer starts)",
    "10. Known-not-done (honest non-goals; QA judges against these)",
    "11. v1 appendix (deferred work, open risks)",
)


def severity_rubric_block() -> str:
    """The SINGLE severity rubric (plan review and QA share it verbatim).

    Canonical wording: governance/flow-governance.md §6 — the three P0/P1/P2
    lines below mirror that section EXACTLY; the drift guard in test_prompts
    parses the doc and asserts line-level equality (change both together)."""
    return (
        "## Severity rubric (canonical — the same bar every round)\n"
        "- P0 — data error / security hole / contract break / feature unusable.\n"
        "- P1 — clear behavioral defect, or output that misleads its users.\n"
        "- P2 — improvement; listed separately, NEVER mixed into P0/P1.\n"
        "Blocking = OPEN P0 + P1 only; P2 never blocks. The engine derives the\n"
        "blocking count from your findings list itself — a self-reported count\n"
        "that disagrees with your own findings is a gate failure.\n"
    )


def finding_id_stability_block() -> str:
    return (
        "## Finding-id stability contract\n"
        "- Give every finding a short stable id (e.g. `PR-3`). REUSE exactly\n"
        "  that id in later rounds for the same underlying issue; never\n"
        "  renumber a surviving finding.\n"
        "- New issues get NEW ids; never recycle the id of a closed finding.\n"
        "- If id stability is broken anyway, the engine folds findings by a\n"
        "  (severity, first-evidence-file, category) heuristic and round\n"
        "  arithmetic is judged against the folded identity.\n"
    )


def _plan_section_contract_block() -> str:
    lines = "\n".join(f"- {s}" for s in PLAN_SECTIONS)
    return (
        "## Plan document contract (the 11-section skeleton — all sections "
        "present, in order)\n"
        f"{lines}\n"
    )


def _skill_selection_block(catalog_index: Sequence[tuple[str, str]],
                           rejected_skills: Sequence[dict]) -> str:
    rows = "\n".join(f"- `{sid}` — {title}" for sid, title in catalog_index)
    out = (
        "## Skill self-selection (optional, fail-closed)\n"
        "You MAY request up to "
        f"{MAX_PLAN_REQUESTED_SKILLS} skills from the CLOSED catalog below via\n"
        "`requested_skills`. Rules: requested_skills ⊆ catalog, ≤ "
        f"{MAX_PLAN_REQUESTED_SKILLS}, and each id\n"
        "must be role-compatible with the roles it mounts to (plan + deliver/"
        "triage;\n"
        "NEVER qa — judge independence). Unknown or incompatible ids are "
        "REJECTED,\n"
        "recorded in the flow state, and surfaced back to you — they are never\n"
        "silently dropped or silently mounted.\n\n"
        "Catalog index (id — title):\n"
        f"{rows}\n"
    )
    if rejected_skills:
        rej = "\n".join(f"- `{r.get('id')}`: {r.get('reason')}"
                        for r in rejected_skills)
        out += (
            "\nPreviously REJECTED skill requests (do not re-request; recorded "
            "on the audit spine):\n"
            f"{rej}\n"
        )
    return out


def _plan_output_contract_block() -> str:
    return (
        "## Output contract (schemas/flow/flow-plan-verdict.schema.json)\n"
        "Return EXACTLY ONE JSON object, nothing else:\n"
        "```json\n"
        "{\n"
        '  "schema": "flow-plan-verdict@1",\n'
        '  "round": <this round number>,\n'
        '  "plan_markdown": "<the FULL plan document (all 11 sections)>",\n'
        '  "requested_skills": ["<catalog id>", ...],\n'
        '  "locked_decisions": ["<decision>", ...],\n'
        '  "scope": {\n'
        '    "do_not_touch": ["<glob>", ...],\n'
        '    "deliberately_not_delivered": ["<non-goal>", ...]\n'
        "  },\n"
        '  "responses_to_findings": [\n'
        '    {"finding_id": "<open finding id>", "response": "<how the revision '
        'addresses or answers it>"}\n'
        "  ]\n"
        "}\n"
        "```\n"
        "- You are READ-ONLY: the ENGINE writes docs/plans/<flow_id>/PLAN.md\n"
        "  (+ versioned history) from `plan_markdown` — do not write files.\n"
        "- Round ≥ 2 MUST carry a `responses_to_findings` entry for EVERY open\n"
        "  finding id in the round ledger (the engine cross-checks coverage;\n"
        "  a missing response is a gate failure).\n"
        "- `scope.do_not_touch` is mechanically enforced against the deliver\n"
        "  diff later — author it deliberately.\n"
    )


def _locked_decisions_rule_block(locked_decisions: Sequence[str]) -> str:
    out = (
        "## Locked-decision rule (append-only)\n"
        "Locked decisions from earlier rounds MUST NOT be overturned or\n"
        "silently dropped. If a review finding forces a change to a locked\n"
        "decision, record the overturn EXPLICITLY in section 3 with the\n"
        "finding id and rationale — never rewrite history.\n"
    )
    if locked_decisions:
        rows = "\n".join(f"- {d}" for d in locked_decisions)
        out += f"\nCurrently locked:\n{rows}\n"
    return out


def project_plan_prompt(*, flow_id: str, mission: dict,
                        requirement_markdown: str, round_number: int,
                        catalog_index: Sequence[tuple[str, str]],
                        current_plan_markdown: Optional[str] = None,
                        latest_review_verdict_json: Optional[str] = None,
                        round_history_md: str = "",
                        re_scope_guidance: str = "",
                        rejected_skills: Sequence[dict] = (),
                        locked_decisions: Sequence[str] = ()) -> str:
    """The flow_plan spawn projection. Round 1 drafts; round N revises against
    the engine round-ledger + the latest plan-review verdict (verbatim)."""
    mission_id = str((mission or {}).get("id", ""))
    mission_goal = str((mission or {}).get("goal", ""))
    parts: list[str] = [
        f"# Flow Plan Agent — flow `{flow_id}`, round {round_number}\n",
        ("You are the PLAN agent of the aidazi flow chain (plan → adversarial "
         "plan review → HUMAN plan signoff → deliver → qa). Produce a "
         "professional, executable-as-written plan document. You do not "
         "implement anything and you do not write files — you RETURN the plan; "
         "the engine materializes and versions it.\n"),
        "## Mission (charter fragment)\n"
        f"- id: {mission_id}\n"
        f"- goal: {mission_goal}\n",
        "## Requirement (engine snapshot — the running authority)\n"
        "```markdown\n"
        f"{requirement_markdown.rstrip()}\n"
        "```\n",
        _plan_section_contract_block(),
    ]
    if round_number == 1:
        parts.append(_skill_selection_block(catalog_index, rejected_skills))
    else:
        parts += [
            f"## Current plan (v{round_number - 1} — revise THIS document)\n"
            "```markdown\n"
            f"{(current_plan_markdown or '').rstrip()}\n"
            "```\n",
            "## Latest plan-review verdict (verbatim)\n"
            "```json\n"
            f"{(latest_review_verdict_json or '').rstrip()}\n"
            "```\n",
            round_history_md.rstrip() + "\n" if round_history_md else "",
            _locked_decisions_rule_block(locked_decisions),
            _skill_selection_block(catalog_index, rejected_skills),
        ]
        if re_scope_guidance:
            parts.append(
                "## HUMAN re-scope guidance (a signed decision — binding)\n"
                f"{re_scope_guidance.rstrip()}\n")
    parts.append(_plan_output_contract_block())
    return "\n".join(p for p in parts if p)


def _review_output_contract_block() -> str:
    return (
        "## Output contract (schemas/flow/flow-plan-review-verdict.schema.json)\n"
        "Structure your judgment as the strict review grammar — a\n"
        "`## Findings` list where every finding is tagged `[P0|P1|P2]`, closed\n"
        "by `## Verdict` with the exact line `VERDICT: PASS/FAIL (N P0, M P1)`\n"
        "— and return it as EXACTLY ONE JSON object mapping that grammar:\n"
        "```json\n"
        "{\n"
        '  "schema": "flow-plan-review-verdict@1",\n'
        '  "round": <this round number>,\n'
        '  "decision": "pass" | "fail",\n'
        '  "blocking_count": <N P0 + M P1, from YOUR findings below>,\n'
        '  "summary": "<one-paragraph judgment>",\n'
        '  "findings": [\n'
        "    {\n"
        '      "id": "<stable id, e.g. PR-1>",\n'
        '      "severity": "P0" | "P1" | "P2",\n'
        '      "evidence": ["<file:line or file:line-line>", ...],\n'
        '      "rationale": "<what is wrong, why it matters, what would fix it>",\n'
        '      "claim_verified": true | false,\n'
        '      "category": "correctness | completeness | feasibility | scope | '
        'risk | consistency | other"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n"
        "- `decision` MUST be `pass` iff you report ZERO open P0/P1 findings.\n"
        "- `claim_verified` is true ONLY if you verified the claim against the\n"
        "  cited evidence IN THIS SESSION (not recalled, not assumed).\n"
        "- Every `evidence` entry must be a real `file:line` citation.\n"
    )


def project_plan_review_prompt(*, flow_id: str, round_number: int,
                               plan_doc_path: str, plan_doc_sha256: str,
                               plan_markdown: str,
                               round_history_md: str = "",
                               locked_decisions: Sequence[str] = ()) -> str:
    """The flow_plan_review spawn projection — adversarial, read-only, judges
    ONLY the plan document."""
    parts: list[str] = [
        f"# Flow Plan-Review Agent — flow `{flow_id}`, round {round_number}\n",
        ("You are the ADVERSARIAL plan reviewer (read-only, independent "
         "harness/model). Judge ONLY the plan document below — not the "
         "requirement's wisdom, not hypothetical implementations.\n"),
        "## Review method (be adversarial, be concrete)\n"
        "- VERIFY every file:line factual claim the plan makes against the\n"
        "  repository — a claim you did not verify is `claim_verified: false`.\n"
        "- Hunt design flaws: races, semantic gaps, migration/back-compat\n"
        "  breaks, test-coverage gaps, security holes.\n"
        "- Demand the plan be EXECUTABLE AS WRITTEN: exact files, symbols,\n"
        "  behavior, and a test plan that would actually prove it.\n"
        "- Do not re-litigate the plan's locked decisions on taste alone; a\n"
        "  locked decision is only a finding when it is demonstrably defective.\n",
        "## Plan under review\n"
        f"- engine-materialized at: `{plan_doc_path}` "
        f"(sha256 `{plan_doc_sha256}`)\n"
        "```markdown\n"
        f"{plan_markdown.rstrip()}\n"
        "```\n",
        severity_rubric_block(),
        finding_id_stability_block(),
    ]
    if locked_decisions:
        rows = "\n".join(f"- {d}" for d in locked_decisions)
        parts.append("## Locked decisions (append-only; re-litigate only on "
                     "demonstrated defect)\n" + rows + "\n")
    if round_number == 1 or not round_history_md:
        parts.append("## Round history\nRound 1 — no prior rounds.\n")
    else:
        parts += [
            round_history_md.rstrip() + "\n",
            "## Round-N discipline\n"
            "- Judge ONLY the revised plan as it now stands.\n"
            "- Do NOT re-raise resolved findings unless the resolution itself\n"
            "  is defective — then re-raise under the SAME finding id with the\n"
            "  defect named.\n"
            "- Apply the SAME severity bar as round 1 (no drift, no fatigue).\n",
        ]
    parts.append(_review_output_contract_block())
    return "\n".join(p for p in parts if p)


def _deliver_output_contract_block() -> str:
    return (
        "## Output contract (schemas/flow/flow-deliver-verdict.schema.json)\n"
        "Return EXACTLY ONE JSON object, nothing else:\n"
        "```json\n"
        "{\n"
        '  "schema": "flow-deliver-verdict@1",\n'
        '  "summary": "<what was delivered, honestly>",\n'
        '  "gates": [\n'
        '    {"name": "<gate>", "cmd": "<command you ran>",\n'
        '     "status": "pass" | "fail" | "skipped",\n'
        '     "output_tail": "<REAL output tail — never a paraphrase>"}\n'
        "  ],\n"
        '  "e2e_smoke": {"performed": true | false,\n'
        '                "description": "<the ONE live smoke you ran>",\n'
        '                "result": "pass" | "fail"},\n'
        '  "commit_refs": ["<commit sha>", ...],\n'
        '  "known_not_done": ["<honest not-done vs the signed plan>", ...]\n'
        "}\n"
        "```\n"
        "- If you are GENUINELY BLOCKED (missing dependency, contradictory\n"
        '  requirement, broken environment): add "blocked": {"reason": "<why>"}\n'
        "  with commit_refs [] and report honestly — the engine escalates to a\n"
        "  human. NEVER fabricate success.\n"
        "- Self-reported gates never substitute for the engine-run eval gate.\n"
    )


def project_deliver_prompt(*, flow_id: str, mission: dict, plan_doc: dict,
                           locked_decisions: Sequence[str] = (),
                           do_not_touch: Sequence[str] = (),
                           deliberately_not_delivered: Sequence[str] = (),
                           eval_cmd: str = "",
                           granted_skills: Sequence[str] = (),
                           qa_round_context: str = "",
                           eval_retry_context: str = "") -> str:
    """The flow_deliver spawn projection (Cluster C; PLAN §4.2 deliver_pending
    + §5.4 compact-flow-deliver-prompt shape).

    ``plan_doc`` is the state-recorded ``{path, sha256, version}`` triple —
    the prompt POINTS at the engine-committed PLAN document (the deliverer
    reads it from the repo and verifies the sha) rather than embedding it.
    ``qa_round_context`` is empty for the initial deliver; Cluster D passes the
    rendered triage context (QA findings + dispositions) through the SAME
    parameter. ``eval_retry_context`` carries the engine-run eval failure tail
    for the single bounded re-spawn."""
    mission_id = str((mission or {}).get("id", ""))
    mission_goal = str((mission or {}).get("goal", ""))
    plan_path = str((plan_doc or {}).get("path", ""))
    plan_sha = str((plan_doc or {}).get("sha256", ""))
    plan_version = (plan_doc or {}).get("version", "?")
    parts: list[str] = [
        f"# Flow Deliver Agent — flow `{flow_id}`, PLAN v{plan_version}\n",
        ("You are the SINGLE deliver agent of the aidazi flow chain "
         "(plan → plan review → HUMAN plan signoff → deliver → qa). Implement "
         "the ENTIRE human-signed plan in this one session — the plan is the "
         "requirements document; there is no milestone split.\n"),
        "## Mission (charter fragment)\n"
        f"- id: {mission_id}\n"
        f"- goal: {mission_goal}\n",
        "## The signed plan (your ONLY scope envelope)\n"
        f"- read it from the repo: `{plan_path}`\n"
        f"- verify before starting: sha256 `{plan_sha}` (v{plan_version})\n"
        "- If the file is missing or its sha does not match, STOP and return "
        "a blocked verdict — never implement an unverified plan.\n"
        "- Never edit the plan document or anything under `docs/plans/` or "
        "`.orchestrator/flow/` (engine-owned artifact surfaces).\n",
    ]
    envelope: list[str] = ["## Scope envelope (engine-enforced)\n"]
    if locked_decisions:
        envelope.append("Locked decisions (implement as decided — never "
                        "overturn silently):\n" + "\n".join(
                            f"- {d}" for d in locked_decisions) + "\n")
    if do_not_touch:
        envelope.append("do_not_touch (the engine MECHANICALLY checks your "
                        "full diff — committed AND uncommitted — against "
                        "these globs; any hit halts the flow):\n" + "\n".join(
                            f"- `{g}`" for g in do_not_touch) + "\n")
    if deliberately_not_delivered:
        envelope.append("Deliberately NOT delivered (signed non-goals — do "
                        "not implement):\n" + "\n".join(
                            f"- {x}" for x in deliberately_not_delivered)
                        + "\n")
    if len(envelope) > 1:
        parts.append("".join(envelope))
    if eval_retry_context:
        parts.append(
            "## Previous eval-gate failure (this is the SINGLE bounded retry)\n"
            "The engine ran the deterministic eval gate after your previous "
            "attempt and it FAILED. Fix the cause, then re-run the gates "
            "yourself before returning — a second engine-side failure halts "
            "to a human.\n"
            "```\n"
            f"{eval_retry_context.rstrip()}\n"
            "```\n")
    parts.append(
        "## Offline gates (bring them to green BEFORE returning)\n"
        "- Run the plan's tests/lint/build gates yourself and report each in "
        "`gates` with its REAL output tail.\n"
        + (f"- The ENGINE then deterministically re-runs the charter eval "
           f"gate: `{eval_cmd}` (CWD = the run artifacts dir; "
           f"$EVAL_REPO_DIR = the work repo). It fails ⇒ one bounded retry, "
           f"then a human gate.\n" if eval_cmd else "")
        + "- Self-reported green never substitutes for the engine-run gate.\n")
    parts.append(
        "## Live end-to-end smoke (ONE bounded run)\n"
        "Run the plan's live e2e smoke EXACTLY ONCE if the delivery has a "
        "runnable surface: one bounded run, no retry loops, no polling. "
        "Report it honestly in `e2e_smoke` (performed + pass/fail). If "
        "nothing is live-runnable, report performed: false with the reason "
        "in `description`.\n")
    parts.append(
        "## Commit discipline\n"
        "- Commit your work under the convention `feat(<scope>): <what>` "
        "(logically grouped commits are fine) BEFORE returning.\n"
        "- The engine requires a CLEAN tree when you return — uncommitted "
        "work is a hard fail; commits are the delivery unit.\n"
        "- Never rewrite history past the engine-recorded baseline and never "
        "create commits outside this repo.\n")
    if granted_skills:
        rows = "\n".join(f"- `{s}`" for s in granted_skills)
        parts.append(
            "## Granted skills (plan-requested, human-signed via the charter "
            "overlay)\n"
            f"{rows}\n"
            "Their guidance is mounted into this session; apply them where "
            "relevant.\n")
    if qa_round_context:
        parts.append(qa_round_context.rstrip() + "\n")
    parts.append(_deliver_output_contract_block())
    return "\n".join(p for p in parts if p)


def _qa_output_contract_block() -> str:
    return (
        "## Output contract (schemas/flow/flow-qa-verdict.schema.json)\n"
        "Return EXACTLY ONE JSON object, nothing else:\n"
        "```json\n"
        "{\n"
        '  "schema": "flow-qa-verdict@1",\n'
        '  "round": <this round number>,\n'
        '  "decision": "pass" | "fail",\n'
        '  "blocking_count": <N P0 + M P1, from YOUR findings below>,\n'
        '  "summary": "<one-paragraph judgment>",\n'
        '  "findings": [\n'
        "    {\n"
        '      "id": "<stable id, e.g. QA-1>",\n'
        '      "severity": "P0" | "P1" | "P2",\n'
        '      "evidence": ["<file:line or file:line-line>", ...],\n'
        '      "repro": "<the REAL commands you ran + the REAL output tail '
        'that reproduces it>",\n'
        '      "rationale": "<issue — why it matters — fix direction>"\n'
        "    }\n"
        "  ],\n"
        '  "artifacts": ["<evidence path RELATIVE to the report dir, e.g. '
        'notes.md — never absolute>", ...],\n'
        '  "investigated_false_positives": [\n'
        '    {"claim": "<what you suspected>",\n'
        '     "why_not_a_finding": "<what ruled it out>"}\n'
        "  ],\n"
        '  "tests_added": ["<test file/id you authored>", ...],\n'
        '  "environmental_failures": [\n'
        '    {"description": "<environment-attributed failure>",\n'
        '     "evidence": "<real output>"}\n'
        "  ]\n"
        "}\n"
        "```\n"
        "- `decision` MUST be `pass` iff your findings contain ZERO P0/P1 —\n"
        "  the exact `NO P0/P1 ISSUES` claim (P2s may still be listed).\n"
        "- A finding WITHOUT an executed repro is schema-invalid; format each\n"
        "  finding as `[P0|P1] file:line — issue — why — fix`.\n"
        "- `investigated_false_positives` is MANDATORY (empty list allowed):\n"
        "  suspicions you chased and ruled out are REPORTED, never dropped.\n"
        "- Environmental failures go in `environmental_failures`, NEVER into\n"
        "  findings — they must not inflate the blocking count.\n"
    )


def project_qa_prompt(*, flow_id: str, mission: dict, plan_doc: dict,
                      round_number: int,
                      write_allowlist: Sequence[str],
                      do_not_touch: Sequence[str],
                      report_dir: str,
                      stack_recipe: str = "",
                      deliberately_not_delivered: Sequence[str] = (),
                      env_fixtures: Sequence[dict] = (),
                      reverify_round_context: str = "") -> str:
    """The flow_qa spawn projection (Cluster D; PLAN §4.2 qa_pending + §5.4
    compact-qa-prompt shape). Round 1 verifies the whole delivery; round ≥ 2
    re-verifies with ``reverify_round_context`` (prior findings + fixes
    applied + deliberate out-of-scope + pre-declared environmental failures +
    重点复核 focus) projected by the engine."""
    mission_id = str((mission or {}).get("id", ""))
    mission_goal = str((mission or {}).get("goal", ""))
    plan_path = str((plan_doc or {}).get("path", ""))
    plan_sha = str((plan_doc or {}).get("sha256", ""))
    plan_version = (plan_doc or {}).get("version", "?")
    parts: list[str] = [
        f"# Flow QA Agent — flow `{flow_id}`, QA round {round_number}\n",
        ("You are the INDEPENDENT QA agent of the aidazi flow chain "
         "(different model + isolated stack from the deliverer). "
         "先读计划与交付记录，这是你的需求书 — the human-signed plan IS the "
         "requirements document; judge the delivery against it end-to-end.\n"),
        "## Mission (charter fragment)\n"
        f"- id: {mission_id}\n"
        f"- goal: {mission_goal}\n",
        "## The signed plan (your requirements document)\n"
        f"- read it from the repo: `{plan_path}`\n"
        f"- verify before starting: sha256 `{plan_sha}` (v{plan_version})\n"
        "- Judge WHAT WAS DELIVERED against WHAT THE PLAN PROMISED —\n"
        "  including its test plan and its honest known-not-done list.\n",
    ]
    if stack_recipe:
        parts.append(
            "## Isolated stack recipe (charter tooling.qa.stack_recipe)\n"
            "Set up and verify through YOUR OWN stack — never through the "
            "deliverer's artifacts:\n"
            "```\n"
            f"{stack_recipe.rstrip()}\n"
            "```\n")
    wl_rows = "\n".join(f"- `{g}`" for g in write_allowlist)
    dnt_rows = "\n".join(f"- `{g}`" for g in do_not_touch)
    parts.append(
        "## Write discipline (engine-enforced per round, fail-closed)\n"
        "You may write ONLY inside this allowlist (plus the report dir "
        "below):\n"
        f"{wl_rows}\n"
        + (("These surfaces are FORBIDDEN (charter do_not_touch — functional "
            "code):\n" + dnt_rows + "\n") if dnt_rows else "")
        + f"Report dir (engine-injected, always writable): `{report_dir}`\n"
        "  List `artifacts` RELATIVE to this dir (e.g. `notes.md`), never "
        "as absolute paths.\n"
        "- NEVER modify functional code — report defects, do not fix them.\n"
        "- NEVER commit — the engine treats any commit ahead of the round\n"
        "  baseline as a violation; leave your writes uncommitted.\n"
        "- Every write outside the allowlist QUARANTINES your whole verdict\n"
        "  behind a human gate (the engine diffs the round mechanically).\n")
    parts.append(severity_rubric_block())
    parts.append(finding_id_stability_block())
    parts.append(
        "## Verification discipline\n"
        "- Report ONLY defects you ACTUALLY verified in this session, each\n"
        "  with a real repro: the commands you ran + the real output tail.\n"
        "- Chase your suspicions; anything you ruled out goes into\n"
        "  `investigated_false_positives` — an empty section is a claim.\n"
        "- MUTATION-VERIFY every test you author: prove it fails when the\n"
        "  defect is present (or when you re-introduce it) before you cite\n"
        "  it as evidence.\n"
        "- Failures attributable to the ENVIRONMENT are reported separately\n"
        "  and never counted as blocking.\n")
    if deliberately_not_delivered:
        rows = "\n".join(f"- {x}" for x in deliberately_not_delivered)
        parts.append(
            "## Deliberately NOT delivered (signed non-goals — not defects)\n"
            f"{rows}\n")
    if env_fixtures:
        rows = "\n".join(f"- {e.get('id')}: {e.get('note')}"
                         for e in env_fixtures)
        parts.append(
            "## Environment fixtures / known pitfalls (carried between "
            "rounds)\n"
            f"{rows}\n")
    if reverify_round_context:
        parts.append(reverify_round_context.rstrip() + "\n")
    parts.append(_qa_output_contract_block())
    return "\n".join(p for p in parts if p)


def _triage_output_contract_block() -> str:
    return (
        "## Output contract (schemas/flow/flow-triage-verdict.schema.json)\n"
        "Return EXACTLY ONE JSON object, nothing else:\n"
        "```json\n"
        "{\n"
        '  "schema": "flow-triage-verdict@1",\n'
        '  "round": <the QA round being triaged>,\n'
        '  "dispositions": [\n'
        '    {"finding_id": "<QA finding id>",\n'
        '     "disposition": "accepted" | "rejected",\n'
        '     "rationale": "<REQUIRED for rejected — recorded permanently>"}\n'
        "  ],\n"
        '  "commit_ref": "<the fix commit sha>" | null,\n'
        '  "summary": "<what you fixed / why you rejected>"\n'
        "}\n"
        "```\n"
        "- `commit_ref` is null ONLY when EVERY disposition is rejected\n"
        "  (nothing to fix); with ≥ 1 accepted the engine verifies the commit\n"
        "  exists and is NEW since the round baseline.\n"
    )


def project_triage_prompt(*, flow_id: str, mission: dict, plan_doc: dict,
                          qa_round: int, qa_verdict_json: str,
                          round_history_md: str = "",
                          open_blocking_ids: Sequence[str] = (),
                          locked_decisions: Sequence[str] = (),
                          do_not_touch: Sequence[str] = (),
                          deliberately_not_delivered: Sequence[str] = (),
                          eval_cmd: str = "",
                          granted_skills: Sequence[str] = (),
                          eval_retry_context: str = "") -> str:
    """The flow_deliver TRIAGE-mode spawn projection (Cluster D; PLAN §4.2
    triage_fix_pending). One session: triage every open blocking finding +
    fix the accepted ones + commit. Standalone projection (not a
    ``qa_round_context`` overlay on the deliver prompt) because the triage
    spawn's OUTPUT contract is the flow-triage-verdict schema, not the
    deliver verdict."""
    mission_id = str((mission or {}).get("id", ""))
    mission_goal = str((mission or {}).get("goal", ""))
    plan_path = str((plan_doc or {}).get("path", ""))
    plan_sha = str((plan_doc or {}).get("sha256", ""))
    plan_version = (plan_doc or {}).get("version", "?")
    parts: list[str] = [
        f"# Flow Deliver Agent — TRIAGE mode, flow `{flow_id}`, "
        f"QA round {qa_round}\n",
        ("You are the deliverer, and the ONLY triage author (F#5): in THIS "
         "session, triage every open blocking QA finding — ACCEPT it and fix "
         "it now, or REJECT it with a WRITTEN rationale (recorded "
         "permanently in the round ledger; if QA re-raises a rejected "
         "finding next round, the flow escalates to a human deadlock "
         "arbitration).\n"),
        "## Mission (charter fragment)\n"
        f"- id: {mission_id}\n"
        f"- goal: {mission_goal}\n",
        "## The signed plan (your ONLY scope envelope)\n"
        f"- read it from the repo: `{plan_path}`\n"
        f"- verify before starting: sha256 `{plan_sha}` (v{plan_version})\n"
        "- Never edit the plan document, anything under `docs/plans/` or\n"
        "  `.orchestrator/flow/`, or anything QA wrote (reports/tests are\n"
        "  QA's record — you answer them in dispositions, not by editing).\n",
        "## The QA verdict you are triaging (verbatim)\n"
        "```json\n"
        f"{qa_verdict_json.rstrip()}\n"
        "```\n",
    ]
    if round_history_md:
        parts.append(round_history_md.rstrip() + "\n")
    if open_blocking_ids:
        rows = "\n".join(f"- {fid}" for fid in open_blocking_ids)
        parts.append(
            "## Open blocking findings — EVERY one of these needs a "
            "disposition\n"
            f"{rows}\n"
            "A missing disposition, or one naming an unknown finding id, is "
            "an engine gate failure.\n")
    envelope: list[str] = ["## Scope envelope (engine-enforced)\n"]
    if locked_decisions:
        envelope.append("Locked decisions (never overturn silently):\n"
                        + "\n".join(f"- {d}" for d in locked_decisions) + "\n")
    if do_not_touch:
        envelope.append("do_not_touch (the engine mechanically checks this "
                        "round's delta AND the cumulative delta vs the "
                        "signed plan):\n"
                        + "\n".join(f"- `{g}`" for g in do_not_touch) + "\n")
    if deliberately_not_delivered:
        envelope.append("Deliberately NOT delivered (signed non-goals):\n"
                        + "\n".join(f"- {x}"
                                    for x in deliberately_not_delivered)
                        + "\n")
    if len(envelope) > 1:
        parts.append("".join(envelope))
    if eval_retry_context:
        parts.append(
            "## Previous eval-gate failure (this is the SINGLE bounded "
            "retry)\n"
            "The engine ran the deterministic eval gate after your previous "
            "triage attempt and it FAILED. Fix the cause, then re-run the "
            "gates yourself before returning — a second engine-side failure "
            "halts to a human.\n"
            "```\n"
            f"{eval_retry_context.rstrip()}\n"
            "```\n")
    parts.append(
        "## Commit discipline\n"
        f"- Commit the accepted fixes as ONE commit: `fix(scope): 闭合 qa "
        f"评审 R{qa_round} 的 N×P0+M×P1` (N/M = the accepted counts).\n"
        "- Stage ONLY the paths you changed for the fix "
        "(`git add -- <paths>`); NEVER `git add -A` or `git add .` — QA's "
        "uncommitted allowlisted files must not be silently folded into "
        "your fix commit.\n"
        "- The engine requires a CLEAN tree when you return — except QA's "
        "own uncommitted allowlisted artifacts, which you leave AS-IS "
        "(never edit, never delete, never commit). If EVERY disposition is "
        "rejected, change NOTHING and return commit_ref null.\n"
        "- Never rewrite history past the round baseline.\n"
        + (f"- The ENGINE then re-runs the eval gate: `{eval_cmd}` "
           f"(one bounded retry, then a human gate) before the next QA "
           f"round.\n" if eval_cmd else ""))
    if granted_skills:
        rows = "\n".join(f"- `{s}`" for s in granted_skills)
        parts.append(
            "## Granted skills (plan-requested, human-signed via the charter "
            "overlay)\n"
            f"{rows}\n")
    parts.append(_triage_output_contract_block())
    return "\n".join(p for p in parts if p)


def project_ship_summary(*, flow_id: str, mission: dict, plan_doc: dict,
                         effective_signoff_digest: str,
                         final_head: dict,
                         qa_round_rows: Sequence[dict],
                         eval_rows: Sequence[dict],
                         environmental: Sequence[dict] = (),
                         committed_paths: Sequence[str] = (),
                         worktree_paths: Sequence[str] = (),
                         list_cap: int = 50) -> str:
    """RESULTS.md — the ship summary the human signs against (PLAN §4.2
    ship_signoff_pending). PURE + DETERMINISTIC: no clock, no filesystem —
    re-entry regenerates byte-identical content from unchanged state, so a
    previously authored ship decision's ``results_sha`` stays bindable.

    ``qa_round_rows``: dicts {round, phase, reported, fixed, rejected,
    resolved, remaining}. ``eval_rows``: dicts {label, cmd, returncode,
    timed_out, ok, evidence_dir}."""
    mission_id = str((mission or {}).get("id", ""))
    mission_goal = str((mission or {}).get("goal", ""))

    def capped(rows: list[str]) -> list[str]:
        if len(rows) <= list_cap:
            return rows
        return rows[:list_cap] + [f"- … (+{len(rows) - list_cap} more)"]

    lines: list[str] = [
        f"# RESULTS — flow `{flow_id}`",
        "",
        f"- mission: {mission_id} — {mission_goal}",
        f"- signed plan: `{(plan_doc or {}).get('path')}` "
        f"(sha256 `{(plan_doc or {}).get('sha256')}`, "
        f"v{(plan_doc or {}).get('version')})",
        f"- effective signoff digest (delta-chain head): "
        f"`{effective_signoff_digest}`",
        f"- final head: `{(final_head or {}).get('oid')}` on "
        f"`{(final_head or {}).get('ref')}`",
        "",
        "## Regression matrix (engine-run eval gates)",
        "",
        "| gate | cmd | exit | ok |",
        "|---|---|---|---|",
    ]
    for row in eval_rows:
        rc = ("timeout" if row.get("timed_out") else row.get("returncode"))
        ok = "PASS" if row.get("ok") else "FAIL"
        lines.append(f"| {row.get('label')} | `{row.get('cmd')}` | {rc} "
                     f"| {ok} |")
    if not eval_rows:
        lines.append("| (none) | — | — | — |")
    lines += [
        "",
        "## Round arithmetic (engine round-ledger — authoritative)",
        "",
        "报出 counts BLOCKING (P0+P1) findings raised that round — P2s "
        "appear in the ledger but are never counted here.",
        "",
        "| 轮次 | 范围 | 报出 | 处置 | 剩余 |",
        "|---|---|---|---|---|",
    ]
    tot_reported = tot_disposed = 0
    final_remaining = 0
    for row in qa_round_rows:
        disposed = (f"fixed {row.get('fixed', 0)} / rejected "
                    f"{row.get('rejected', 0)} / resolved "
                    f"{row.get('resolved', 0)}")
        lines.append(
            f"| R{row.get('round')} | {row.get('phase')} "
            f"| {row.get('reported')} | {disposed} "
            f"| {row.get('remaining')} |")
        tot_reported += int(row.get("reported", 0))
        tot_disposed += (int(row.get("fixed", 0)) + int(row.get("rejected", 0))
                         + int(row.get("resolved", 0)))
        final_remaining = int(row.get("remaining", 0))
    if not qa_round_rows:
        lines.append("| (none) | — | — | — | — |")
    lines.append(f"| **合计** | qa | {tot_reported} | {tot_disposed} "
                 f"| {final_remaining} |")
    lines += ["", "## Environmental failures (QA-declared, never blocking)",
              ""]
    if environmental:
        lines += capped([f"- {e.get('id')}: {e.get('note')}"
                         for e in environmental])
    else:
        lines.append("- (none declared)")
    lines += ["", "## Deliver diff summary (cumulative vs the signed plan "
                  "baseline)", ""]
    lines.append(f"Committed paths ({len(committed_paths)}):")
    lines += capped([f"- `{p}`" for p in committed_paths] or ["- (none)"])
    lines.append("")
    lines.append(f"Uncommitted worktree paths ({len(worktree_paths)}) — "
                 f"QA reports / engine sidecars stay uncommitted by design:")
    lines += capped([f"- `{p}`" for p in worktree_paths] or ["- (none)"])
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "MAX_PLAN_REQUESTED_SKILLS",
    "PLAN_SECTIONS",
    "severity_rubric_block",
    "finding_id_stability_block",
    "project_plan_prompt",
    "project_plan_review_prompt",
    "project_deliver_prompt",
    "project_qa_prompt",
    "project_triage_prompt",
    "project_ship_summary",
]
