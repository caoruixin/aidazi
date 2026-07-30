"""Cluster B/C tests — flow.prompts: byte-exact golden fixtures for the four
Cluster-B projections (plan R1, plan RN-with-ledger, plan-review R1,
plan-review RN-with-history) plus the Cluster-C deliver projections (initial
deliver, eval-retry-with-tail) + drift guards (the pinned severity rubric is
the single source in the review prompts — TODO-G2 repoints it at
flow-governance.md when that lands; the projections carry their schema output
contracts and the finding-id stability contract). Pure-function tests: no
engine, no I/O beyond reading the checked-in fixtures."""

import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from flow import prompts  # noqa: E402
from flow.ledger import PHASE_PLAN_REVIEW, RoundLedger  # noqa: E402
from _flow_test_support import finding  # noqa: E402

GOLDEN_DIR = os.path.join(_TESTS_DIR, "fixtures", "golden")

CATALOG_INDEX = (
    ("architecture-decision-records",
     "Architecture Decision Records — author/maintain ADRs"),
    ("writing-plans",
     "Writing Plans — decompose a spec into bite-sized, testable tasks"),
)
MISSION = {"id": "FLOW-G-1", "goal": "Ship the widget importer"}
REQUIREMENT = "# Requirement\n\nShip the widget importer.\n"
PLAN_V2 = "# Plan v2\n\nImport widgets via the batch API.\n"
REVIEW_VERDICT_JSON = (
    '{\n'
    '  "blocking_count": 1,\n'
    '  "decision": "fail",\n'
    '  "findings": [\n'
    '    {\n'
    '      "category": "correctness",\n'
    '      "claim_verified": true,\n'
    '      "evidence": ["docs/plans/flow-g-1/PLAN.md:12"],\n'
    '      "id": "PR-1",\n'
    '      "rationale": "the batch API has no idempotency key",\n'
    '      "severity": "P1"\n'
    '    }\n'
    '  ],\n'
    '  "round": 2,\n'
    '  "schema": "flow-plan-review-verdict@1",\n'
    '  "summary": "one blocking gap"\n'
    '}')
REJECTED = ({"id": "made-up",
             "reason": "not in the closed skill catalog "
                       "(skills/registry.yaml)"},)
LOCKED = ("use sqlite", "batch size 500")


def history_ledger() -> RoundLedger:
    led = RoundLedger("flow-g-1")
    led.add_round(phase=PHASE_PLAN_REVIEW, round_number=1,
                  findings=[finding("PR-1", "P1",
                                    evidence=("docs/plans/flow-g-1/PLAN.md:12",)),
                            finding("PR-2", "P2",
                                    evidence=("docs/plans/flow-g-1/PLAN.md:40",),
                                    category="completeness")],
                  reported_blocking_count=1)
    led.set_scope_manifest(plan_sha256="a" * 64,
                           do_not_touch=["src/legacy/**"],
                           deliberately_not_delivered=["dark mode"],
                           locked_decisions=list(LOCKED))
    led.add_env_fixture("db", "use the seeded sqlite file")
    return led


def build_plan_r1() -> str:
    return prompts.project_plan_prompt(
        flow_id="flow-g-1", mission=MISSION,
        requirement_markdown=REQUIREMENT, round_number=1,
        catalog_index=CATALOG_INDEX)


def build_plan_rn() -> str:
    return prompts.project_plan_prompt(
        flow_id="flow-g-1", mission=MISSION,
        requirement_markdown=REQUIREMENT, round_number=3,
        catalog_index=CATALOG_INDEX,
        current_plan_markdown=PLAN_V2,
        latest_review_verdict_json=REVIEW_VERDICT_JSON,
        round_history_md=history_ledger().render_for_prompt(PHASE_PLAN_REVIEW),
        re_scope_guidance="Cut the exporter; ship import-only.",
        rejected_skills=REJECTED,
        locked_decisions=LOCKED)


def build_review_r1() -> str:
    return prompts.project_plan_review_prompt(
        flow_id="flow-g-1", round_number=1,
        plan_doc_path="docs/plans/flow-g-1/PLAN.md",
        plan_doc_sha256="a" * 64,
        plan_markdown="# Plan v1\n\nImport widgets.\n")


def build_review_rn() -> str:
    return prompts.project_plan_review_prompt(
        flow_id="flow-g-1", round_number=2,
        plan_doc_path="docs/plans/flow-g-1/PLAN.md",
        plan_doc_sha256="b" * 64,
        plan_markdown=PLAN_V2,
        round_history_md=history_ledger().render_for_prompt(PHASE_PLAN_REVIEW),
        locked_decisions=LOCKED)


PLAN_DOC = {"path": "docs/plans/flow-g-1/PLAN.md", "sha256": "c" * 64,
            "version": 3}
EVAL_CMD = 'cd "$EVAL_REPO_DIR" && pytest -q'


def build_deliver_initial() -> str:
    return prompts.project_deliver_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        locked_decisions=LOCKED,
        do_not_touch=("src/legacy/**",),
        deliberately_not_delivered=("dark mode",),
        eval_cmd=EVAL_CMD,
        granted_skills=("writing-plans",))


def build_deliver_retry() -> str:
    return prompts.project_deliver_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        locked_decisions=LOCKED,
        do_not_touch=("src/legacy/**",),
        deliberately_not_delivered=("dark mode",),
        eval_cmd=EVAL_CMD,
        granted_skills=("writing-plans",),
        eval_retry_context="FAILED tests/test_widget.py::test_import - "
                           "KeyError: 'idempotency_key'\n1 failed, 41 passed")


GOLDENS = {
    "plan-r1.md": build_plan_r1,
    "plan-rn-ledger.md": build_plan_rn,
    "plan-review-r1.md": build_review_r1,
    "plan-review-rn-history.md": build_review_rn,
    "deliver-initial.md": build_deliver_initial,
    "deliver-eval-retry.md": build_deliver_retry,
}


class GoldenTests(unittest.TestCase):
    def test_projections_match_goldens_byte_exact(self):
        for name, builder in GOLDENS.items():
            path = os.path.join(GOLDEN_DIR, name)
            with open(path, encoding="utf-8") as fh:
                expected = fh.read()
            self.assertEqual(builder(), expected,
                             f"{name} drifted from its golden fixture")

    def test_projections_are_deterministic(self):
        for name, builder in GOLDENS.items():
            self.assertEqual(builder(), builder(), name)


class DriftGuardTests(unittest.TestCase):
    # TODO-G2: when governance/flow-governance.md lands (cluster G2), it
    # becomes the canonical severity wording — repoint this pinned literal at
    # that document (same text, single source) and assert file-level equality.
    PINNED_RUBRIC_LINES = (
        "- P0 — data error / security hole / contract break / feature "
        "unusable.",
        "- P1 — clear behavioral defect, or output that misleads its users.",
        "- P2 — improvement; listed separately, NEVER mixed into P0/P1.",
    )

    def test_severity_rubric_is_the_pinned_literal(self):
        block = prompts.severity_rubric_block()
        for line in self.PINNED_RUBRIC_LINES:
            self.assertIn(line, block)

    def test_review_prompts_carry_the_single_source_rubric(self):
        block = prompts.severity_rubric_block()
        for built in (build_review_r1(), build_review_rn()):
            self.assertIn(block, built)

    def test_review_prompts_carry_the_strict_output_grammar(self):
        for built in (build_review_r1(), build_review_rn()):
            self.assertIn("## Findings", built)
            self.assertIn("VERDICT: PASS/FAIL (N P0, M P1)", built)
            self.assertIn('"schema": "flow-plan-review-verdict@1"', built)
            for field in ('"id"', '"severity"', '"evidence"', '"rationale"',
                          '"claim_verified"', '"category"'):
                self.assertIn(field, built)
            self.assertIn(prompts.finding_id_stability_block(), built)

    def test_plan_prompts_carry_the_schema_output_contract(self):
        for built in (build_plan_r1(), build_plan_rn()):
            self.assertIn('"schema": "flow-plan-verdict@1"', built)
            for field in ('"plan_markdown"', '"requested_skills"',
                          '"locked_decisions"', '"scope"', '"do_not_touch"',
                          '"responses_to_findings"'):
                self.assertIn(field, built)
            # the 11-section skeleton, in order.
            for section in prompts.PLAN_SECTIONS:
                self.assertIn(section, built)

    def test_plan_prompts_carry_the_skill_selection_contract(self):
        for built in (build_plan_r1(), build_plan_rn()):
            self.assertIn("requested_skills ⊆ catalog", built)
            self.assertIn("writing-plans", built)  # the catalog index
        self.assertIn("made-up", build_plan_rn())  # rejected footer surfaced

    def test_deliver_prompt_carries_the_scope_and_gate_contract(self):
        for built in (build_deliver_initial(), build_deliver_retry()):
            self.assertIn('"schema": "flow-deliver-verdict@1"', built)
            for field in ('"gates"', '"e2e_smoke"', '"commit_refs"',
                          '"known_not_done"', '"blocked"'):
                self.assertIn(field, built)
            # signed PLAN pointer + sha + version — never an embedded copy.
            self.assertIn("docs/plans/flow-g-1/PLAN.md", built)
            self.assertIn("c" * 64, built)
            self.assertIn("v3", built)
            # projected envelope + engine-side gates.
            self.assertIn("src/legacy/**", built)
            self.assertIn("dark mode", built)
            self.assertIn("use sqlite", built)
            self.assertIn(EVAL_CMD, built)
            self.assertIn("EXACTLY ONCE", built)   # ONE bounded live e2e
            self.assertIn("feat(<scope>)", built)  # commit convention
            self.assertIn("writing-plans", built)  # granted-skills note
        # the retry variant carries the REAL failure tail; the initial doesn't.
        self.assertIn("SINGLE bounded retry", build_deliver_retry())
        self.assertIn("KeyError: 'idempotency_key'", build_deliver_retry())
        self.assertNotIn("SINGLE bounded retry", build_deliver_initial())

    def test_deliver_prompt_qa_round_context_is_projected_verbatim(self):
        ctx = "## QA round context (triage)\n- QA-1 [P0] open: fix the import"
        built = prompts.project_deliver_prompt(
            flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
            eval_cmd=EVAL_CMD, qa_round_context=ctx)
        self.assertIn(ctx, built)

    def test_rn_prompts_carry_history_and_discipline(self):
        rn = build_plan_rn()
        self.assertIn("Round history (engine round-ledger", rn)
        self.assertIn("Latest plan-review verdict (verbatim)", rn)
        self.assertIn("Cut the exporter; ship import-only.", rn)
        self.assertIn("Locked-decision rule (append-only)", rn)
        review_rn = build_review_rn()
        self.assertIn("do not re-raise resolved findings", review_rn.lower())
        self.assertIn("SAME severity bar", review_rn)
        # R1 review carries the empty-history marker instead.
        self.assertIn("Round 1 — no prior rounds.", build_review_r1())


if __name__ == "__main__":
    unittest.main()
