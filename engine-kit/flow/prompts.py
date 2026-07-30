#!/usr/bin/env python3
"""flow.prompts — pure, deterministic spawn-prompt projections
(flow-orchestration PLAN §4.1 prompts.py).

Cluster B ships the PLAN + PLAN-REVIEW projections; the deliver / qa / triage
(+ ship summary) projections land with Clusters C/D IN THIS MODULE — keep the
same shape: one pure ``project_<role>_prompt(...) -> str`` per spawn kind plus
shared single-source blocks (severity rubric, finding-id stability contract).

Every function is a PURE ``str`` producer: no clock, no filesystem, no
randomness — the same inputs always render the same bytes (golden-tested under
``tests/fixtures/golden/``). The ENGINE reads files/state and passes content in.

TODO-G2: ``severity_rubric_block`` pins the canonical severity wording locally
until ``governance/flow-governance.md`` lands (cluster G2) — once G2 lands, that
document becomes the canonical source and the drift guard in test_prompts must
be repointed at it (same literal, single source).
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
    """The SINGLE severity rubric (plan review and QA share it verbatim)."""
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


__all__ = [
    "MAX_PLAN_REQUESTED_SKILLS",
    "PLAN_SECTIONS",
    "severity_rubric_block",
    "finding_id_stability_block",
    "project_plan_prompt",
    "project_plan_review_prompt",
]
