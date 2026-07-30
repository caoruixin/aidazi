"""Cluster G3+E drift guards — templates/flow/* ↔ prompts.py projections,
role cards ↔ skills/registry.yaml defaults ↔ load_sizer cold-start sets, and
the charter template ↔ the validator checkpoint tuple.

The flow templates are PROJECTION MIRRORS (nobody hand-authors instances):
each documents the engine projection with pinned literal blocks. These tests
pin the cheap, load-bearing literals in BOTH the template file and the real
projection output (whitespace-normalized), so neither side can drift silently
— plus the cite-never-copy rule for the severity rubric (canonical home:
governance/flow-governance.md §6; test_prompts pins prompt-vs-doc equality)."""

import os
import re
import sys
import unittest

import yaml

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR,
           os.path.join(_ENGINE_KIT_DIR, "validators"),
           os.path.join(_ENGINE_KIT_DIR, "orchestrator")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from flow import prompts  # noqa: E402
from flow.ledger import PHASE_QA, RoundLedger  # noqa: E402
from flow import qa_loop as flow_qa  # noqa: E402
from _flow_test_support import finding  # noqa: E402

TPL_DIR = os.path.join(_REPO_ROOT, "templates", "flow")
CARD_DIR = os.path.join(_REPO_ROOT, "role-cards", "flow")

CARDS = {
    "flow_plan": "plan-agent.md",
    "flow_plan_review": "plan-review-agent.md",
    "flow_deliver": "flow-deliver-agent.md",
    "flow_qa": "qa-agent.md",
}


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _norm(s: str) -> str:
    return " ".join(s.split())


def _tpl(name: str) -> str:
    return _read(os.path.join(TPL_DIR, name))


class TemplateProjectionDriftTests(unittest.TestCase):
    """Each pinned literal must live in BOTH the template mirror and the real
    projection output (whitespace-normalized) — a one-sided edit fails."""

    def assert_mirrored(self, template_name: str, projection: str,
                        literals: list):
        tpl = _norm(_tpl(template_name))
        proj = _norm(projection)
        for lit in literals:
            n = _norm(lit)
            self.assertIn(n, tpl, f"{template_name} lost literal: {lit!r}")
            self.assertIn(n, proj,
                          f"projection for {template_name} lost: {lit!r}")

    def test_plan_doc_template_mirrors_plan_sections(self):
        tpl = _tpl("flow-plan-doc.md")
        for section in prompts.PLAN_SECTIONS:
            self.assertIn(section, tpl,
                          f"flow-plan-doc.md lost section {section!r}")

    def test_compact_plan_prompt_mirror(self):
        proj = prompts.project_plan_prompt(
            flow_id="f", mission={"id": "M", "goal": "g"},
            requirement_markdown="req", round_number=1,
            catalog_index=(("writing-plans", "t"),))
        self.assert_mirrored("compact-plan-prompt.md", proj, [
            '"schema": "flow-plan-verdict@1"',
            "requested_skills ⊆ catalog",
            "You are READ-ONLY: the ENGINE writes docs/plans/<flow_id>/PLAN.md",
            "is mechanically enforced against the deliver diff later — "
            "author it deliberately",
        ])

    def test_compact_plan_review_prompt_mirror(self):
        proj = prompts.project_plan_review_prompt(
            flow_id="f", round_number=1, plan_doc_path="p",
            plan_doc_sha256="s", plan_markdown="plan")
        self.assert_mirrored("compact-plan-review-prompt.md", proj, [
            "VERDICT: PASS/FAIL (N P0, M P1)",
            '"schema": "flow-plan-review-verdict@1"',
            "`decision` MUST be `pass` iff you report ZERO open P0/P1 "
            "findings.",
            "`claim_verified` is true ONLY if you verified the claim against "
            "the cited evidence IN THIS SESSION",
        ])

    def test_compact_deliver_prompt_mirror(self):
        proj = prompts.project_deliver_prompt(
            flow_id="f", mission={}, plan_doc={"path": "p", "sha256": "s",
                                               "version": 1},
            eval_cmd="true")
        tproj = prompts.project_triage_prompt(
            flow_id="f", mission={}, plan_doc={"path": "p", "sha256": "s",
                                               "version": 1},
            qa_round=1, qa_verdict_json="{}",
            open_blocking_ids=("QA-1",))
        self.assert_mirrored("compact-flow-deliver-prompt.md", proj, [
            '"schema": "flow-deliver-verdict@1"',
            "EXACTLY ONCE",
            "Self-reported green never substitutes for the engine-run gate.",
        ])
        self.assert_mirrored("compact-flow-deliver-prompt.md", tproj, [
            '"schema": "flow-triage-verdict@1"',
            "fix(scope): 闭合 qa 评审 R",
            "EVERY one of these needs a disposition",
        ])
        # the shared convention token appears in both modes' pinned sets.
        self.assertIn("feat(<scope>)", _tpl("compact-flow-deliver-prompt.md"))
        self.assertIn("feat(<scope>)", proj)

    def test_compact_qa_prompt_mirror(self):
        proj = prompts.project_qa_prompt(
            flow_id="f", mission={}, plan_doc={"path": "p", "sha256": "s",
                                               "version": 1},
            round_number=1, write_allowlist=("e2e/**",),
            do_not_touch=("src/**",), report_dir="r")
        self.assert_mirrored("compact-qa-prompt.md", proj, [
            '"schema": "flow-qa-verdict@1"',
            "NO P0/P1 ISSUES",
            "NEVER modify functional code",
            "NEVER commit",
            "MUTATION-VERIFY",
            "investigated_false_positives",
            "[P0|P1] file:line — issue — why — fix",
        ])

    def test_triage_ledger_template_mirrors_renderers(self):
        led = RoundLedger("f")
        led.add_round(phase=PHASE_QA, round_number=1,
                      findings=[finding("QA-1", "P0",
                                        evidence=("src/x.py:1",))],
                      reported_blocking_count=1, close_unraised=False)
        led.set_status(PHASE_QA, "QA-1", "fixed", commit_ref="abc1234")
        history = led.render_for_prompt(PHASE_QA)
        reverify = flow_qa.render_reverify_context(led, 2)
        results = prompts.project_ship_summary(
            flow_id="f", mission={}, plan_doc={},
            effective_signoff_digest="d", final_head={},
            qa_round_rows=[{"round": 1, "phase": "qa", "reported": 1,
                            "fixed": 1, "rejected": 0, "resolved": 0,
                            "remaining": 0}],
            eval_rows=[])
        tpl = _norm(_tpl("flow-triage-ledger.md"))
        for lit, out in [
            ("### Round history (engine round-ledger — authoritative)",
             history),
            ("| Round | Findings (id [sev] status) | Dispositions this round "
             "| Open blocking after |", history),
            ("### 重点复核 (focus of this round)", reverify),
            ("re-raise ONLY if you still disagree",
             flow_qa.render_reverify_context(_rejected_ledger(), 2)),
            ("| 轮次 | 范围 | 报出 | 处置 | 剩余 |", results),
        ]:
            self.assertIn(_norm(lit), tpl,
                          f"flow-triage-ledger.md lost: {lit!r}")
            self.assertIn(_norm(lit), _norm(out),
                          f"renderer output lost: {lit!r}")

    def test_severity_rubric_cited_never_copied(self):
        # cite-never-copy: the canonical three rubric lines live ONLY in
        # governance/flow-governance.md §6 + the prompt block. Templates and
        # role cards must not carry a divergent (or even verbatim) copy.
        rubric_line = "- P0 — data error"
        for d, names in ((TPL_DIR, sorted(os.listdir(TPL_DIR))),
                         (CARD_DIR, sorted(os.listdir(CARD_DIR)))):
            for name in names:
                if not name.endswith((".md", ".yaml")):
                    continue
                body = _read(os.path.join(d, name))
                self.assertNotIn(rubric_line, body,
                                 f"{name} copies the severity rubric — cite "
                                 f"governance/flow-governance.md §6 instead")


def _rejected_ledger() -> RoundLedger:
    led = RoundLedger("f")
    led.add_round(phase=PHASE_QA, round_number=1,
                  findings=[finding("QA-2", "P1", evidence=("src/y.py:2",))],
                  reported_blocking_count=1, close_unraised=False)
    led.set_status(PHASE_QA, "QA-2", "rejected", rationale="as designed")
    return led


class CardRegistryLoadSizerDriftTests(unittest.TestCase):
    """Role cards ↔ skills/registry.yaml role_defaults ↔ load_sizer flow
    cold-start sets: the same facts stated in three places must agree."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(_REPO_ROOT, "skills", "registry.yaml"),
                  encoding="utf-8") as fh:
            cls.registry = yaml.safe_load(fh)
        import load_sizer
        cls.ls = load_sizer

    def _card(self, role: str) -> str:
        return _read(os.path.join(CARD_DIR, CARDS[role]))

    def test_card_skill_defaults_match_registry(self):
        defaults = self.registry["role_defaults"]
        for role in CARDS:
            card = self._card(role)
            m = re.search(r"`role_defaults\.%s`:\s*`\[([^\]]*)\]`" % role,
                          card)
            self.assertIsNotNone(
                m, f"{CARDS[role]} §6 must cite role_defaults.{role} as a "
                   f"`[...]` literal")
            card_ids = [x.strip() for x in m.group(1).split(",") if x.strip()]
            self.assertEqual(card_ids, list(defaults[role]),
                             f"{CARDS[role]} skill defaults drifted from "
                             f"skills/registry.yaml role_defaults.{role}")

    def test_registry_flow_defaults_are_plan_5_1(self):
        d = self.registry["role_defaults"]
        self.assertEqual(d["flow_plan"],
                         ["writing-plans", "brainstorming",
                          "architecture-decision-records"])
        self.assertEqual(d["flow_plan_review"], ["code-review-excellence"])
        self.assertEqual(d["flow_deliver"], ["test-driven-development"])
        self.assertEqual(d["flow_qa"], ["advanced-evaluation"])

    def test_card_cold_start_matches_load_sizer(self):
        for role in CARDS:
            card = self._card(role)
            roots = self.ls.ROLE_COLD_START[role]
            card_path = f"role-cards/flow/{CARDS[role]}"
            self.assertEqual(
                [(p, purpose) for p, purpose in roots
                 if purpose == "role_card"],
                [(card_path, "role_card")],
                f"{role}: load_sizer card root drifted")
            for p, _purpose in roots:
                if p == card_path:
                    continue  # the card doesn't name itself by path
                self.assertIn(
                    f"aidazi/{p}", card,
                    f"{CARDS[role]} §3 cold-start list drifted from "
                    f"load_sizer ROLE_COLD_START[{role}] entry {p}")
            # the trio is named in every card's §3.
            for trio_doc in ("constitution-core.md", "authoring-kernel.md",
                             "context_briefing.md"):
                self.assertIn(trio_doc, card)
            # flow-governance is an on-demand POINTER, never a cold-start root.
            self.assertNotIn(
                ("governance/flow-governance.md", "briefing"), roots)
            self.assertIn("flow-governance.md", card)  # the pointer exists

    def test_every_root_exists_on_disk(self):
        for role in CARDS:
            sized = self.ls.size_load_set(
                self.ls.role_cold_start_roots(role),
                repo_root=self.ls.REPO_ROOT_DEFAULT)
            self.assertEqual(sized["missing"], [], role)


class CharterTemplateCheckpointDriftTests(unittest.TestCase):
    def test_flow_charter_template_names_the_9_checkpoints(self):
        import charter_validator as cv
        tpl = _read(os.path.join(TPL_DIR, "mission-charter.flow.yaml"))
        for cid in cv.FLOW_MANDATORY_CHECKPOINTS:
            self.assertIn(cid, tpl,
                          f"mission-charter.flow.yaml no longer documents "
                          f"mandatory checkpoint {cid!r}")
        self.assertEqual(len(cv.FLOW_MANDATORY_CHECKPOINTS), 9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
