"""Cluster B/C tests — flow.prompts: byte-exact golden fixtures for the four
Cluster-B projections (plan R1, plan RN-with-ledger, plan-review R1,
plan-review RN-with-history) plus the Cluster-C deliver projections (initial
deliver, eval-retry-with-tail) + drift guards (the severity rubric's canonical
source is governance/flow-governance.md §6 since cluster G2 — the guard parses
the doc and pins doc-vs-prompt line equality; the projections carry their
schema output contracts and the finding-id stability contract). Pure-function
tests: no engine, no I/O beyond reading the checked-in fixtures + the
governance doc."""

import os
import re
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from flow import prompts  # noqa: E402
from flow import qa_loop as flow_qa  # noqa: E402
from flow.ledger import PHASE_PLAN_REVIEW, PHASE_QA, RoundLedger  # noqa: E402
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


# --------------------------------------------------------------------------- #
# Cluster D builders (qa / triage / ship summary).
# --------------------------------------------------------------------------- #
QA_ALLOWLIST = ("e2e/**", "docs/qa-reports/**")
QA_DNT = ("src/**",)
QA_REPORT_DIR = "/runs/flow-g-1/rounds/qa/round-02"


def qa_history_ledger() -> RoundLedger:
    """One triaged QA round: QA-1 fixed, QA-2 rejected, QA-3 P2 open."""
    led = RoundLedger("flow-g-1")
    led.add_round(
        phase=PHASE_QA, round_number=1,
        findings=[
            {"id": "QA-1", "severity": "P0",
             "evidence": ["src/widget.py:10"]},
            {"id": "QA-2", "severity": "P1",
             "evidence": ["src/widget.py:44"]},
            {"id": "QA-3", "severity": "P2", "evidence": ["docs/usage.md:3"]},
        ],
        reported_blocking_count=2, close_unraised=False)
    led.set_status(PHASE_QA, "QA-1", "fixed", commit_ref="abc1234")
    led.set_status(PHASE_QA, "QA-2", "rejected",
                   rationale="works as designed per PLAN §3")
    led.set_scope_manifest(plan_sha256="a" * 64,
                           do_not_touch=["src/legacy/**"],
                           deliberately_not_delivered=["dark mode"],
                           locked_decisions=list(LOCKED))
    led.add_env_fixture("qa-env-r1-1", "flaky DNS in the sandbox "
                                       "(evidence: curl: (6))")
    return led


def build_qa_r1() -> str:
    return prompts.project_qa_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        round_number=1,
        write_allowlist=QA_ALLOWLIST,
        do_not_touch=QA_DNT,
        report_dir="/runs/flow-g-1/rounds/qa/round-01",
        stack_recipe="python -m venv .qa-venv && .qa-venv/bin/pip install -e .",
        deliberately_not_delivered=("dark mode",))


def build_qa_reverify() -> str:
    led = qa_history_ledger()
    return prompts.project_qa_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        round_number=2,
        write_allowlist=QA_ALLOWLIST,
        do_not_touch=QA_DNT,
        report_dir=QA_REPORT_DIR,
        deliberately_not_delivered=("dark mode",),
        env_fixtures=led.env_fixtures,
        reverify_round_context=flow_qa.render_reverify_context(led, 2))


def build_triage() -> str:
    led = qa_history_ledger()
    return prompts.project_triage_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        qa_round=1,
        qa_verdict_json='{\n  "round": 1,\n  "schema": "flow-qa-verdict@1"\n}',
        round_history_md=led.render_for_prompt(PHASE_QA),
        open_blocking_ids=("QA-1", "QA-2"),
        locked_decisions=LOCKED,
        do_not_touch=("src/legacy/**",),
        deliberately_not_delivered=("dark mode",),
        eval_cmd=EVAL_CMD,
        granted_skills=("writing-plans",))


def build_triage_retry() -> str:
    return prompts.project_triage_prompt(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        qa_round=1,
        qa_verdict_json='{\n  "round": 1,\n  "schema": "flow-qa-verdict@1"\n}',
        open_blocking_ids=("QA-1",),
        do_not_touch=("src/legacy/**",),
        eval_cmd=EVAL_CMD,
        eval_retry_context="FAILED tests/test_widget.py::test_import - "
                           "KeyError: 'idempotency_key'\n1 failed, 41 passed")


def build_results() -> str:
    return prompts.project_ship_summary(
        flow_id="flow-g-1", mission=MISSION, plan_doc=PLAN_DOC,
        effective_signoff_digest="b" * 64,
        final_head={"oid": "d" * 40, "ref": "refs/heads/main"},
        qa_round_rows=[
            {"round": 1, "phase": "qa", "reported": 2, "fixed": 1,
             "rejected": 1, "resolved": 0, "remaining": 0},
            {"round": 2, "phase": "qa", "reported": 0, "fixed": 0,
             "rejected": 0, "resolved": 0, "remaining": 0},
        ],
        eval_rows=[
            {"label": "deliver-s0003", "cmd": EVAL_CMD, "returncode": 0,
             "timed_out": False, "ok": True, "evidence_dir": "eval/runs/"
                                                            "deliver-s0003"},
            {"label": "triage-s0005", "cmd": EVAL_CMD, "returncode": 0,
             "timed_out": False, "ok": True, "evidence_dir": "eval/runs/"
                                                             "triage-s0005"},
        ],
        environmental=[{"id": "qa-env-r1-1",
                        "note": "flaky DNS in the sandbox "
                                "(evidence: curl: (6))"}],
        committed_paths=["src/widget.py", "tests/test_widget.py"],
        worktree_paths=["docs/qa-reports/r1.md"])


GOLDENS = {
    "plan-r1.md": build_plan_r1,
    "plan-rn-ledger.md": build_plan_rn,
    "plan-review-r1.md": build_review_r1,
    "plan-review-rn-history.md": build_review_rn,
    "deliver-initial.md": build_deliver_initial,
    "deliver-eval-retry.md": build_deliver_retry,
    "qa-r1.md": build_qa_r1,
    "qa-reverify-rn.md": build_qa_reverify,
    "triage.md": build_triage,
    "triage-eval-retry.md": build_triage_retry,
    "results.md": build_results,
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
    # G2 repoint: governance/flow-governance.md §6 is the CANONICAL severity
    # wording; severity_rubric_block mirrors its three P0/P1/P2 lines VERBATIM.
    # The guard parses the doc (no pinned copy here) and asserts line-level
    # doc-vs-prompt equality, so the two sources cannot drift apart silently.
    FLOW_GOVERNANCE_PATH = os.path.join(
        os.path.dirname(_ENGINE_KIT_DIR), "governance", "flow-governance.md")

    @staticmethod
    def _rubric_lines(text):
        """The '- P0/P1/P2 — …' bullet lines of a text block, in order."""
        return [ln for ln in text.splitlines()
                if ln.startswith(("- P0 — ", "- P1 — ", "- P2 — "))]

    def _doc_section_6(self):
        with open(self.FLOW_GOVERNANCE_PATH, encoding="utf-8") as fh:
            doc = fh.read()
        m = re.search(r"^## §6 .*?$(.*?)(?=^## §|\Z)", doc,
                      re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(
            m, "governance/flow-governance.md has no '## §6 …' section — the "
               "canonical severity rubric home moved without updating this "
               "drift guard")
        return m.group(1)

    def test_severity_rubric_equals_flow_governance_section_6(self):
        doc_lines = self._rubric_lines(self._doc_section_6())
        block_lines = self._rubric_lines(prompts.severity_rubric_block())
        self.assertEqual(
            len(doc_lines), 3,
            f"flow-governance.md §6 must carry exactly the three P0/P1/P2 "
            f"rubric lines (found {len(doc_lines)}: {doc_lines!r})")
        self.assertEqual(
            block_lines, doc_lines,
            "severity_rubric_block no longer mirrors the canonical rubric in "
            "governance/flow-governance.md §6 — change both together (and "
            "re-hash the doc in constraint-inventory/_sources.yaml)")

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

    def test_qa_prompt_carries_the_independence_and_evidence_contract(self):
        for built in (build_qa_r1(), build_qa_reverify()):
            self.assertIn('"schema": "flow-qa-verdict@1"', built)
            for field in ('"decision"', '"blocking_count"', '"findings"',
                          '"repro"', '"investigated_false_positives"',
                          '"tests_added"', '"environmental_failures"',
                          '"artifacts"'):
                self.assertIn(field, built)
            # The signed plan IS the requirement doc (yusi discipline).
            self.assertIn("先读计划与交付记录，这是你的需求书", built)
            self.assertIn("docs/plans/flow-g-1/PLAN.md", built)
            self.assertIn("c" * 64, built)
            # Write discipline: allowlist + do_not_touch + report dir +
            # never-edit-functional-code + never-commit.
            self.assertIn("e2e/**", built)
            self.assertIn("src/**", built)
            self.assertIn("NEVER modify functional code", built)
            self.assertIn("NEVER commit", built)
            # Verification discipline: repro / false positives / mutation.
            self.assertIn("real repro", built)
            self.assertIn("investigated_false_positives", built)
            self.assertIn("MUTATION-VERIFY", built)
            self.assertIn("NO P0/P1 ISSUES", built)
            # Single-source severity rubric + finding-id stability contract.
            self.assertIn(prompts.severity_rubric_block(), built)
            self.assertIn(prompts.finding_id_stability_block(), built)
        # The R1 prompt carries the stack recipe; the reverify round carries
        # the projected re-verification context + env fixtures instead.
        self.assertIn("Isolated stack recipe", build_qa_r1())
        rn = build_qa_reverify()
        self.assertIn("Re-verification context (QA round 2)", rn)
        self.assertIn("重点复核", rn)
        self.assertIn("abc1234", rn)                    # the fix to re-verify
        self.assertIn("works as designed per PLAN §3", rn)  # the rejection
        self.assertIn("qa-env-r1-1", rn)

    def test_triage_prompt_carries_the_disposition_contract(self):
        built = build_triage()
        self.assertIn('"schema": "flow-triage-verdict@1"', built)
        for field in ('"dispositions"', '"finding_id"', '"disposition"',
                      '"rationale"', '"commit_ref"'):
            self.assertIn(field, built)
        # F#5: only triage author; rejection needs a WRITTEN rationale.
        self.assertIn("ONLY triage author", built)
        self.assertIn("WRITTEN rationale", built)
        # Every open blocking id is listed and demanded.
        self.assertIn("QA-1", built)
        self.assertIn("QA-2", built)
        self.assertIn("EVERY one of these needs a disposition", built)
        # The commit convention + engine eval re-run.
        self.assertIn("fix(scope): 闭合 qa 评审 R1 的 N×P0+M×P1", built)
        self.assertIn(EVAL_CMD, built)
        # The retry variant carries the tail; the initial doesn't.
        retry = build_triage_retry()
        self.assertIn("SINGLE bounded retry", retry)
        self.assertIn("KeyError: 'idempotency_key'", retry)
        self.assertNotIn("SINGLE bounded retry", built)

    def test_ship_summary_carries_the_round_arithmetic_shape(self):
        built = build_results()
        self.assertIn("| 轮次 | 范围 | 报出 | 处置 | 剩余 |", built)
        self.assertIn("| R1 | qa | 2 | fixed 1 / rejected 1 / resolved 0 "
                      "| 0 |", built)
        self.assertIn("| **合计** | qa | 2 | 2 | 0 |", built)
        self.assertIn("Regression matrix", built)
        self.assertIn("deliver-s0003", built)
        self.assertIn("Environmental failures", built)
        self.assertIn("qa-env-r1-1", built)
        self.assertIn("Deliver diff summary", built)
        self.assertIn("src/widget.py", built)
        self.assertIn("b" * 64, built)      # effective signoff digest
        self.assertIn("d" * 40, built)      # final head oid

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
