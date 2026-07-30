"""Cluster B tests — flow.plan_loop + flow.ledger + flow.skills_select: the
plan ↔ plan-review convergence loop (6-round convergence, engine-derived
blocking counts, dry-stop / threshold-8 / same-P0-streak nonconvergence
triggers + their decision kinds), the skill self-selection flow (closed
catalog, cap 4, role compatibility, grant mounting + QA independence), PLAN
document materialization, ledger persistence/schema-validity, and the offline
Cluster-B+C milestone proof (--requirement fresh start → plan rounds →
plan_signoff rc10 → --sign-plan → resume → REAL deliver → qa_pending stub
boundary) at the CLI surface. Hermetic: MockAdapter canned multi-round
verdicts, temp git repos, injected clock."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR, os.path.join(_ENGINE_KIT_DIR, "audit")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log  # noqa: E402
import effective_role_config as effective_roles  # noqa: E402
from jsonschema import Draft202012Validator  # noqa: E402

from adapters import MockAdapter  # noqa: E402
from flow import cli, plan_loop, skills_select  # noqa: E402
from flow.engine import (  # noqa: E402
    EXIT_DONE, EXIT_ENDED, EXIT_PAUSED, FlowEngine)
from flow.ledger import (  # noqa: E402
    PHASE_PLAN_REVIEW, RoundLedger)
from flow.plan_loop import (  # noqa: E402
    CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE, PlanLoop)
from flow.state import (  # noqa: E402
    STATE_HALTED, STATE_PLAN_PENDING,
    STATE_PLAN_REVIEW_PENDING, STATE_PLAN_SIGNOFF_PENDING, FlowHardFail)
from _flow_test_support import (  # noqa: E402
    FakeClock,
    committing_deliver,
    finding,
    flow_charter,
    make_git_repo,
    plan_verdict,
    read_state_json,
    review_verdict,
    write_decision,
    write_requirement,
)

FLOW_ID = "flow-b-1"

_LEDGER_SCHEMA_PATH = os.path.join(_REPO_ROOT, "schemas", "flow",
                                   "flow-round-ledger.schema.json")
with open(_LEDGER_SCHEMA_PATH, encoding="utf-8") as _fh:
    LEDGER_SCHEMA = json.load(_fh)


class PlanLoopTestBase(unittest.TestCase):
    """Temp home per test: repo/ (git), run/ (outside the repo), requirement."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.run_dir = os.path.join(self.tmp, "run")
        self.requirement = write_requirement(self.tmp)
        self.charter = flow_charter()
        self.clock = FakeClock()

    def engine(self, canned=None, charter=None) -> FlowEngine:
        self.adapters = {role: MockAdapter(dict(canned or {}), harness="mock")
                         for role in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(
            charter if charter is not None else self.charter,
            self.repo,
            adapters=self.adapters,
            flow_id=FLOW_ID,
            run_dir=self.run_dir,
            clock=self.clock,
            requirement_path=self.requirement,
        )
        self.loop = plan_loop.wire(eng)
        return eng

    def start_and_proceed(self, canned=None, charter=None) -> tuple[FlowEngine, int]:
        """Fresh start → mission_start pause → proceed → drive the plan loop.
        Returns (engine, rc-of-the-post-proceed drive)."""
        eng = self.engine(canned=canned, charter=charter)
        rc = eng.run()
        self.assertEqual(rc, EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        return eng, eng.run(resume=True)

    def decide(self, eng: FlowEngine, kind: str, name: str = "d",
               action_fields=None) -> int:
        dp = os.path.join(self.tmp, f"{name}.json")
        write_decision(dp, FLOW_ID, eng.state.halt, kind,
                       action_fields=action_fields)
        eng.ingest_decision(dp)
        return eng.run(resume=True)

    def audit_events(self, eng: FlowEngine, type_: str) -> list:
        path = os.path.join(self.run_dir, "audit", f"flow-{FLOW_ID}.jsonl")
        return [e for e in audit_log.read_events(path)
                if e.get("type") == type_]

    def ledger(self) -> RoundLedger:
        return RoundLedger.load(os.path.join(self.run_dir, "round-ledger.json"))


#: distinct reviewer categories per round — realistic (successive DIFFERENT
#: findings in the same plan document) and what keeps the conservative
#: (severity, evidence-file, category) fallback from folding them.
CATEGORIES = ("correctness", "completeness", "feasibility", "scope",
              "risk", "consistency", "security", "other")


def convergence_canned(fail_rounds: int) -> dict:
    """FAIL×N with shrinking findings → PASS: each FAIL round reports exactly
    one NEW P1 finding (prior one no longer raised ⇒ engine folds it fixed),
    every plan revision responds to the finding open at that point."""
    canned = {}
    for r in range(1, fail_rounds + 2):
        canned[("plan", r - 1)] = plan_verdict(
            r, locked=["use sqlite"],
            respond_to=([f"N{r - 1}"] if r > 1 else None),
            requested=(["writing-plans"] if r == 1 else None))
        if r <= fail_rounds:
            canned[("plan_review", r - 1)] = review_verdict(
                r, [finding(f"N{r}", "P1",
                            evidence=(f"docs/plans/x.md:{r * 10}",),
                            category=CATEGORIES[(r - 1) % len(CATEGORIES)])])
        else:
            canned[("plan_review", r - 1)] = review_verdict(r, [])
    return canned


class ConvergenceTests(PlanLoopTestBase):
    def test_six_round_convergence_reaches_signoff_gate(self):
        eng, rc = self.start_and_proceed(convergence_canned(5))
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_PLAN_SIGNOFF_PENDING)
        self.assertEqual(eng.state.plan_round, 6)
        self.assertEqual(eng.state.plan_loop["reviews_committed"], 6)
        # PLAN.md + full PLAN.vN history materialized by the ENGINE.
        doc_dir = os.path.join(self.repo, "docs", "plans", FLOW_ID)
        self.assertTrue(os.path.isfile(os.path.join(doc_dir, "PLAN.md")))
        for n in range(1, 7):
            self.assertTrue(
                os.path.isfile(os.path.join(doc_dir, f"PLAN.v{n}.md")),
                f"PLAN.v{n}.md missing")
        with open(os.path.join(doc_dir, "PLAN.md"), encoding="utf-8") as fh:
            self.assertIn("revision 6", fh.read())
        self.assertEqual(eng.state.plan_doc["version"], 6)
        # Ledger: 6 review rounds, folded statuses, derived counts.
        led = self.ledger()
        rounds = led.rounds_for(PHASE_PLAN_REVIEW)
        self.assertEqual([r.round for r in rounds], [1, 2, 3, 4, 5, 6])
        self.assertEqual([r.derived_blocking_count for r in rounds],
                         [1, 1, 1, 1, 1, 0])
        final = {f.id: f.status for f in rounds[-1].findings}
        self.assertEqual(final, {f"N{i}": "fixed" for i in range(1, 6)})
        self.assertEqual(led.open_blocking_ids(PHASE_PLAN_REVIEW), [])

    def test_rounds_ledger_persisted_and_schema_valid(self):
        self.start_and_proceed(convergence_canned(2))
        path = os.path.join(self.run_dir, "round-ledger.json")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        errors = list(Draft202012Validator(LEDGER_SCHEMA).iter_errors(doc))
        self.assertEqual(errors, [])
        self.assertEqual(doc["flow_id"], FLOW_ID)
        # scope manifest carries the plan's envelopes + locked decisions.
        sm = doc["scope_manifest"]
        self.assertEqual(sm["do_not_touch"], ["src/legacy/**"])
        self.assertEqual(sm["locked_decisions"], ["use sqlite"])
        self.assertEqual(sm["plan_sha256"], doc and
                         read_state_json(self.run_dir)["plan_doc"]["sha256"])

    def test_derived_vs_reported_blocking_mismatch_is_gate_hard_fail(self):
        canned = {
            ("plan", 0): plan_verdict(1),
            # findings say 1 blocking; the model claims 3 — engine derives.
            ("plan_review", 0): review_verdict(
                1, [finding("PR-1", "P0")], blocking=3),
        }
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.state, STATE_HALTED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "deliver_gate_hard_fail")
        self.assertIn("engine-derived", eng.state.halt["reason"])
        # the inconsistent round was NEVER persisted into the ledger.
        led = self.ledger()
        self.assertEqual(led.rounds_for(PHASE_PLAN_REVIEW), [])

    def test_pass_decision_with_open_blocking_is_gate_hard_fail(self):
        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(
                1, [finding("PR-1", "P0")], decision="pass", blocking=1),
        }
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "deliver_gate_hard_fail")
        self.assertIn("contradicts", eng.state.halt["reason"])

    def test_revision_without_response_for_open_finding_is_gate_hard_fail(self):
        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(1, [finding("PR-1", "P1")]),
            ("plan", 1): plan_verdict(2),  # NO responses_to_findings
        }
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "deliver_gate_hard_fail")
        self.assertIn("PR-1", eng.state.halt["reason"])
        self.assertIn("responses_to_findings", eng.state.halt["reason"])

    def test_plan_round_self_report_mismatch_is_gate_hard_fail(self):
        canned = {("plan", 0): plan_verdict(7)}  # engine is at round 1
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "deliver_gate_hard_fail")
        self.assertIn("self-report mismatch", eng.state.halt["reason"])


class NonconvergenceTriggerTests(PlanLoopTestBase):
    def dry_stop_canned(self) -> dict:
        """The same P1 finding re-raised 3 rounds: rounds 2+3 add NO new key
        while still FAIL ⇒ dry-stop (contested) after round 3."""
        A = lambda r: finding("A-1", "P1")  # noqa: E731
        return {
            ("plan", 0): plan_verdict(1),
            ("plan", 1): plan_verdict(2, respond_to=["A-1"]),
            ("plan", 2): plan_verdict(3, respond_to=["A-1"]),
            ("plan_review", 0): review_verdict(1, [A(1)]),
            ("plan_review", 1): review_verdict(2, [A(2)]),
            ("plan_review", 2): review_verdict(3, [A(3)]),
            ("plan_review", 3): review_verdict(4, []),  # post-rearm PASS
        }

    def test_dry_stop_contested_fires_nonconvergence(self):
        eng, rc = self.start_and_proceed(self.dry_stop_canned())
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE)
        self.assertIn("dry-stop", halt["reason"])
        self.assertEqual(halt["halt_resume_state"], STATE_PLAN_REVIEW_PENDING)
        self.assertEqual(eng.state.plan_loop["rounds_since_new_finding"], 2)

    def test_threshold_8_trigger(self):
        # 8 FAIL rounds, EACH with a new finding (dry counter stays 0, no P0
        # streak) → after review round 8 the default-8 window budget trips.
        canned = {}
        for r in range(1, 9):
            canned[("plan", r - 1)] = plan_verdict(
                r, respond_to=([f"N{r - 1}"] if r > 1 else None))
            canned[("plan_review", r - 1)] = review_verdict(
                r, [finding(f"N{r}", "P1",
                            evidence=(f"docs/plans/x.md:{r * 10}",),
                            category=CATEGORIES[(r - 1) % len(CATEGORIES)])])
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE)
        self.assertIn("threshold", halt["reason"])
        self.assertEqual(eng.state.plan_loop["reviews_committed"], 8)

    def test_same_p0_three_consecutive_rounds_trigger(self):
        # P0 "A-0" survives rounds 1..3 while every round ALSO adds a new P1
        # (dry counter resets each round; threshold 8 not reached) — the
        # STRUCTURAL streak trigger must fire.
        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan", 1): plan_verdict(2, respond_to=["A-0"]),
            ("plan", 2): plan_verdict(3, respond_to=["A-0", "B-2"]),
            ("plan_review", 0): review_verdict(
                1, [finding("A-0", "P0", evidence=("docs/a.md:1",))]),
            ("plan_review", 1): review_verdict(
                2, [finding("A-0", "P0", evidence=("docs/a.md:1",)),
                    finding("B-2", "P1", evidence=("docs/b.md:2",))]),
            ("plan_review", 2): review_verdict(
                3, [finding("A-0", "P0", evidence=("docs/a.md:1",)),
                    finding("B-3", "P1", evidence=("docs/b.md:3",))]),
        }
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE)
        self.assertIn("A-0", halt["reason"])
        self.assertIn("P0", halt["reason"])

    # ---- decision consumption at the nonconvergence pause ----------------- #
    def test_rearm_resets_window_and_continues_to_pass(self):
        eng, rc = self.start_and_proceed(self.dry_stop_canned())
        self.assertEqual(rc, EXIT_PAUSED)
        rc = self.decide(eng, "rearm", "d-rearm",
                         action_fields={"additional_reviews": 2})
        # rearm → plan_review_pending; canned round 4 PASSes → signoff gate.
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        pl = eng.state.plan_loop
        self.assertEqual(pl["window_baseline_round"], 3)
        self.assertEqual(pl["reviews_committed"], 4)
        self.assertEqual(pl["rounds_since_new_finding"], 0)
        # review rounds now EXCEED plan rounds (same plan re-reviewed).
        self.assertEqual(eng.state.plan_round, 3)
        self.assertEqual(
            [r.round for r in self.ledger().rounds_for(PHASE_PLAN_REVIEW)],
            [1, 2, 3, 4])

    def test_re_scope_routes_to_plan_with_guidance_in_next_prompt(self):
        canned = self.dry_stop_canned()
        canned[("plan", 3)] = plan_verdict(4, respond_to=["A-1"])
        canned[("plan_review", 3)] = review_verdict(4, [])
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-rescope.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "re_scope",
                       action_fields={"rationale": "cut the exporter; keep "
                                                   "the importer only"})
        eng.ingest_decision(dp)
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        self.assertEqual(eng.state.plan_loop["re_scope_guidance"],
                         "cut the exporter; keep the importer only")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        prompt4 = self.adapters["plan"].history[3]["prompt"]
        self.assertIn("re-scope guidance", prompt4)
        self.assertIn("cut the exporter; keep the importer only", prompt4)
        # one-shot: consumed by the round it guided.
        self.assertNotIn("re_scope_guidance", eng.state.plan_loop)

    def test_abort_at_nonconvergence_ends_the_flow(self):
        eng, rc = self.start_and_proceed(self.dry_stop_canned())
        self.assertEqual(rc, EXIT_PAUSED)
        rc = self.decide(eng, "abort", "d-abort")
        self.assertEqual(rc, EXIT_ENDED)
        self.assertEqual(eng.state.halt["halt_resume_state"], "")


class SkillFlowTests(PlanLoopTestBase):
    def two_round_canned(self, requested) -> dict:
        return {
            ("plan", 0): plan_verdict(1, requested=requested),
            ("plan", 1): plan_verdict(2, respond_to=["PR-1"]),
            ("plan_review", 0): review_verdict(1, [finding("PR-1", "P1")]),
            ("plan_review", 1): review_verdict(2, []),
        }

    def test_unknown_id_rejected_recorded_audited(self):
        eng, rc = self.start_and_proceed(
            self.two_round_canned(["writing-plans", "made-up-skill"]))
        self.assertEqual(rc, EXIT_PAUSED)
        grant = eng.state.skill_grant
        self.assertEqual(grant["accepted"], ["writing-plans"])
        self.assertEqual(grant["rejected"][0]["id"], "made-up-skill")
        self.assertIn("closed skill catalog", grant["rejected"][0]["reason"])
        events = self.audit_events(eng, "skill_grant")
        self.assertTrue(events)
        self.assertEqual(events[0]["payload"]["accepted"], ["writing-plans"])
        self.assertEqual(events[0]["payload"]["rejected"][0]["id"],
                         "made-up-skill")
        # the rejection is surfaced in the NEXT plan prompt footer.
        prompt2 = self.adapters["plan"].history[1]["prompt"]
        self.assertIn("REJECTED skill requests", prompt2)
        self.assertIn("made-up-skill", prompt2)

    def test_incompatible_judgment_skill_rejected(self):
        eng, rc = self.start_and_proceed(
            self.two_round_canned(["code-review-excellence"]))
        self.assertEqual(rc, EXIT_PAUSED)
        grant = eng.state.skill_grant
        self.assertEqual(grant["accepted"], [])
        self.assertEqual(grant["rejected"][0]["id"], "code-review-excellence")
        self.assertIn("role-skill-model", grant["rejected"][0]["reason"])

    def test_cap_4_enforced_fail_closed(self):
        catalog = skills_select.load_catalog()
        five = ["writing-plans", "brainstorming",
                "architecture-decision-records", "test-driven-development",
                "using-git-worktrees"]
        accepted, rejected = skills_select.validate_requested_skills(
            five, catalog)
        self.assertEqual(len(accepted), 4)
        self.assertEqual(rejected[0]["id"], "using-git-worktrees")
        self.assertIn("cap", rejected[0]["reason"])
        # And the verdict schema itself refuses 5 requested ids at the spawn
        # boundary (G1 contract) — belt and braces.
        v = plan_verdict(1, requested=five)
        eng = self.engine({("plan", 0): v})
        rc = eng.run()
        dp = os.path.join(self.tmp, "d-p.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "deliver_gate_hard_fail")
        self.assertIn("schema validation", eng.state.halt["reason"])

    def test_accepted_grant_visible_in_subsequent_spawn_prompt_bytes(self):
        # G3: flow_plan carries registry role DEFAULTS, so round 1 already
        # renders an effective-skills block. The grant proof therefore uses a
        # NON-default catalog id: absent from the round-1 prompt bytes,
        # present (with its SKILL.md binding) after the grant mounts.
        eng, rc = self.start_and_proceed(
            self.two_round_canned(["using-git-worktrees"]))
        self.assertEqual(rc, EXIT_PAUSED)
        prompt1 = self.adapters["plan"].history[0]["prompt"]
        prompt2 = self.adapters["plan"].history[1]["prompt"]
        self.assertIn("Effective role skills", prompt1)  # defaults (G3)
        self.assertNotIn("using-git-worktrees/SKILL.md", prompt1)  # pre-grant
        self.assertIn("Effective role skills", prompt2)  # post-grant
        self.assertIn("using-git-worktrees/SKILL.md", prompt2)
        self.assertIn("SKILL.md", prompt2)

    def test_grant_mounts_deliver_but_never_qa(self):
        eng, rc = self.start_and_proceed(
            self.two_round_canned(["writing-plans"]))
        self.assertEqual(rc, EXIT_PAUSED)
        deliver_cfg = effective_roles.resolve_role_config(
            self.loop.charter_for_spawn("deliver"), "deliver")
        self.assertIn("writing-plans", [s.id for s in deliver_cfg.skills])
        # Independence = NO GRANT LEAKAGE onto the judge roles. Since G3 the
        # judges carry their OWN registry role_defaults (flow_qa:
        # advanced-evaluation; flow_plan_review: code-review-excellence) —
        # the invariant is that the granted id never joins them and their
        # sets stay exactly the defaults.
        qa_cfg = effective_roles.resolve_role_config(
            self.loop.charter_for_spawn("qa"), "qa")
        self.assertEqual([s.id for s in qa_cfg.skills],
                         ["advanced-evaluation"])
        self.assertNotIn("writing-plans", [s.id for s in qa_cfg.skills])
        review_cfg = effective_roles.resolve_role_config(
            self.loop.charter_for_spawn("plan_review"), "plan_review")
        self.assertEqual([s.id for s in review_cfg.skills],
                         ["code-review-excellence"])
        self.assertNotIn("writing-plans",
                         [s.id for s in review_cfg.skills])
        # the signed charter object itself was never mutated.
        self.assertNotIn("skills", self.charter["tooling"]["plan"])

    def test_cap_is_cumulative_across_rounds(self):
        # Verification P1: 4 accepted in round 1 must EXHAUST the cap — a
        # later round's extra request is rejected as over-cap, while
        # re-requesting an ALREADY-granted id stays idempotent (no overflow).
        four = ["writing-plans", "brainstorming",
                "architecture-decision-records", "test-driven-development"]
        canned = {
            ("plan", 0): plan_verdict(1, requested=four),
            ("plan", 1): plan_verdict(
                2, respond_to=["PR-1"],
                requested=["using-git-worktrees", "writing-plans"]),
            ("plan_review", 0): review_verdict(1, [finding("PR-1", "P1")]),
            ("plan_review", 1): review_verdict(2, []),
        }
        eng, rc = self.start_and_proceed(canned)
        self.assertEqual(rc, EXIT_PAUSED)
        grant = eng.state.skill_grant
        self.assertEqual(sorted(grant["accepted"]), sorted(four))
        self.assertEqual(len(grant["accepted"]), 4)  # never ratchets past 4
        self.assertEqual(grant["rejected"][0]["id"], "using-git-worktrees")
        self.assertIn("cumulative", grant["rejected"][0]["reason"])
        # the overflow rejection is audited like every other rejection.
        events = self.audit_events(eng, "skill_grant")
        self.assertEqual(events[1]["payload"]["rejected"][0]["id"],
                         "using-git-worktrees")
        # exactly the four cap-bounded grants mount on deliver — not five.
        deliver_cfg = effective_roles.resolve_role_config(
            self.loop.charter_for_spawn("deliver"), "deliver")
        self.assertEqual(sorted(s.id for s in deliver_cfg.skills),
                         sorted(four))

    def test_disabled_charter_skills_reject_grants(self):
        charter = flow_charter()
        charter["tooling"]["plan"]["skills"] = {"mode": "disable"}
        accepted, rejected = skills_select.validate_requested_skills(
            ["writing-plans"], skills_select.load_catalog(), charter=charter)
        self.assertEqual(accepted, [])
        self.assertIn("disable", rejected[0]["reason"])


class DenylistTripwireTests(unittest.TestCase):
    """Verification P2-6: a TRIPWIRE (not a classifier) tying future
    skills/registry.yaml additions to AUTHOR_MOUNT_DENYLIST. Every catalog
    entry whose id or title carries a judge/review/eval-flavored marker
    (simple case-insensitive substring over id + title) must be either in the
    denylist or in the explicit ALLOW_WITH_RATIONALE map below — so a newly
    vendored judge-flavored skill fails the suite until a human triages it
    into one of the two maps."""

    MARKERS = ("review", "judge", "eval", "acceptance", "verification",
               "critique", "audit")

    #: id → written rationale for why an author-mount is acceptable DESPITE a
    #: marker hit. Empty today; additions require the rationale string.
    ALLOW_WITH_RATIONALE: dict = {}

    def test_judge_flavored_catalog_entries_are_triaged(self):
        catalog = skills_select.load_catalog()
        untriaged = []
        for section in ("skills", "authored"):
            for sid, entry in (catalog.get(section) or {}).items():
                title = str((entry or {}).get("title", ""))
                haystack = f"{sid} {title}".lower()
                if not any(m in haystack for m in self.MARKERS):
                    continue
                if sid in skills_select.AUTHOR_MOUNT_DENYLIST:
                    continue
                if self.ALLOW_WITH_RATIONALE.get(sid):
                    continue
                untriaged.append(sid)
        self.assertEqual(
            untriaged, [],
            f"judge/review/eval-flavored catalog entries not triaged: "
            f"{untriaged} — add each to skills_select.AUTHOR_MOUNT_DENYLIST "
            f"(barred from author roles, with rationale) or to this test's "
            f"ALLOW_WITH_RATIONALE (author-mount acceptable, with rationale)")

    def test_denylist_entries_all_carry_rationales_and_exist_in_catalog(self):
        catalog = skills_select.load_catalog()
        known = skills_select.catalog_ids(catalog)
        for sid, reason in skills_select.AUTHOR_MOUNT_DENYLIST.items():
            self.assertTrue(reason and len(reason) > 20,
                            f"denylist entry {sid!r} needs a real rationale")
            self.assertIn(sid, known,
                          f"denylist entry {sid!r} is not in the catalog "
                          f"(stale entry — remove or fix)")


class LedgerUnitTests(unittest.TestCase):
    GOLDEN = os.path.join(_TESTS_DIR, "fixtures", "golden",
                          "ledger-render.md")

    @staticmethod
    def folded_ledger() -> RoundLedger:
        led = RoundLedger("flow-g-1")
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=1,
                      findings=[finding("PR-1", "P0",
                                        evidence=("docs/a.md:10",)),
                                finding("PR-2", "P2",
                                        evidence=("docs/b.md:20",))],
                      reported_blocking_count=1)
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=2,
                      findings=[finding("PR-1", "P0",
                                        evidence=("docs/a.md:10",)),
                                finding("PR-3", "P1",
                                        evidence=("docs/c.md:30",))],
                      reported_blocking_count=2)
        led.set_scope_manifest(plan_sha256="a" * 64,
                               do_not_touch=["src/**"],
                               deliberately_not_delivered=["dark mode"],
                               locked_decisions=["use sqlite"])
        led.add_env_fixture("db", "use the seeded sqlite file")
        return led

    def test_render_for_prompt_matches_golden(self):
        rendered = self.folded_ledger().render_for_prompt(PHASE_PLAN_REVIEW)
        with open(self.GOLDEN, encoding="utf-8") as fh:
            self.assertEqual(rendered, fh.read())

    def test_folding_statuses_and_derived_counts(self):
        led = self.folded_ledger()
        current = led.current_findings(PHASE_PLAN_REVIEW)
        self.assertEqual(current["PR-1"].status, "open")   # re-raised
        self.assertEqual(current["PR-2"].status, "fixed")  # not re-raised
        self.assertEqual(current["PR-3"].status, "open")   # new in R2
        self.assertEqual(current["PR-3"].first_seen_round, 2)
        self.assertEqual(led.derived_blocking_count(PHASE_PLAN_REVIEW), 2)
        self.assertEqual(led.open_blocking_ids(PHASE_PLAN_REVIEW),
                         ["PR-1", "PR-3"])
        self.assertEqual(led.new_finding_ids(PHASE_PLAN_REVIEW, 2), ["PR-3"])

    def test_broken_id_stability_folds_by_severity_and_evidence_file(self):
        led = RoundLedger("flow-g-2")
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=1,
                      findings=[finding("PR-1", "P0",
                                        evidence=("docs/a.md:10",))],
                      reported_blocking_count=1)
        # the reviewer renames PR-1 → X-9 (same severity + evidence file):
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=2,
                      findings=[finding("X-9", "P0",
                                        evidence=("docs/a.md:12",))],
                      reported_blocking_count=1)
        current = led.current_findings(PHASE_PLAN_REVIEW)
        self.assertNotIn("PR-1", current)          # folded, not duplicated
        self.assertEqual(current["X-9"].first_seen_round, 1)  # identity kept
        self.assertEqual(led.new_finding_ids(PHASE_PLAN_REVIEW, 2), [])
        # the folded identity keeps the P0 streak honest across the rename.
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=3,
                      findings=[finding("X-9", "P0",
                                        evidence=("docs/a.md:12",))],
                      reported_blocking_count=1)
        self.assertEqual(led.p0_streak_ids(PHASE_PLAN_REVIEW, streak=3),
                         ["X-9"])

    def test_ambiguous_heuristic_match_stays_new(self):
        led = RoundLedger("flow-g-3")
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=1,
                      findings=[finding("A", "P1", evidence=("docs/a.md:1",)),
                                finding("B", "P1", evidence=("docs/a.md:2",))],
                      reported_blocking_count=2)
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=2,
                      findings=[finding("C", "P1", evidence=("docs/a.md:3",))],
                      reported_blocking_count=1)
        current = led.current_findings(PHASE_PLAN_REVIEW)
        # two open candidates share the heuristic key → conservative: C is NEW.
        self.assertEqual(current["C"].first_seen_round, 2)
        self.assertEqual(current["A"].status, "fixed")
        self.assertEqual(current["B"].status, "fixed")

    def test_out_of_order_round_and_unknown_disposition_fail_closed(self):
        led = RoundLedger("flow-g-4")
        with self.assertRaises(FlowHardFail):
            led.add_round(phase=PHASE_PLAN_REVIEW, round_number=2,
                          findings=[], reported_blocking_count=0)
        led.add_round(phase=PHASE_PLAN_REVIEW, round_number=1,
                      findings=[finding("A", "P1")], reported_blocking_count=1)
        with self.assertRaises(FlowHardFail):
            led.set_status(PHASE_PLAN_REVIEW, "nope", "fixed")


class MilestoneProofTests(PlanLoopTestBase):
    """The Cluster B+C offline milestone (验证点: 需求→收敛→人签→deliver, 全
    离线) at the CLI surface: --requirement fresh start → plan rounds →
    plan_signoff rc10 → --sign-plan → --resume through the REAL deliver step
    (engine PLAN audit commit → deliver spawn → scope 闸 → eval 门 → QA
    baseline) to the qa_pending stub boundary (Cluster D)."""

    TEMPLATE = os.path.join(_REPO_ROOT, "templates", "flow",
                            "mission-charter.flow.yaml")

    def test_full_offline_milestone_via_cli(self):
        import io
        import contextlib
        import yaml

        with open(self.TEMPLATE, encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)
        # The template's eval gate runs `npm test`; the milestone repo has no
        # npm — pin a hermetic repo-anchored check that PROVES the eval CWD
        # contract end-to-end (it only passes because $EVAL_REPO_DIR anchors
        # the delivered file; the CWD itself is the artifacts dir).
        charter["tooling"]["eval"]["cmd"] = (
            'cd "$EVAL_REPO_DIR" && test -f feature.txt')
        charter_path = os.path.join(self.tmp, "charter.yaml")
        with open(charter_path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(charter, fh, sort_keys=False)
        canned = convergence_canned(1)  # FAIL×1 → PASS (two plan rounds)
        canned[("deliver", 0)] = committing_deliver(
            self.repo, {"feature.txt": "delivered\n"})

        real_builder = cli.build_flow_adapters

        def canned_builder(ch, *, allow_real=False, canned_table=canned):
            return real_builder(ch, allow_real=allow_real, canned=canned_table)

        def run_cli(argv):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with mock.patch.object(cli, "build_flow_adapters",
                                       canned_builder):
                    rc = cli.main(argv)
            return rc, buf.getvalue()

        base = ["--charter", charter_path, "--repo-dir", self.repo,
                "--flow-id", "cli-b-1", "--run-dir", self.run_dir]

        # 1. fresh start → mission_start rc10.
        rc, out = run_cli(base + ["--requirement", self.requirement])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("mission_start", out)

        # 2. proceed → plan R1 → review FAIL → plan R2 → review PASS →
        #    plan_signoff rc10.
        halt = read_state_json(self.run_dir)["halt"]
        dp = os.path.join(self.tmp, "proceed.json")
        write_decision(dp, "cli-b-1", halt, "proceed")
        rc, out = run_cli(base + ["--decision", dp])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("plan_signoff", out)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"], "plan_signoff")
        self.assertEqual(st["plan_round"], 2)
        self.assertEqual(st["spawn_count"], 4)

        # 3. --sign-plan stamps + reports the digest.
        rc, out = run_cli(base + ["--sign-plan", "--signer", "cli-human"])
        self.assertEqual(rc, EXIT_DONE)
        self.assertIn("plan SIGNED", out)
        self.assertIn("signed_scope_hash", out)
        signoff_path = os.path.join(self.run_dir, "signoff.json")
        self.assertTrue(os.path.isfile(signoff_path))
        with open(signoff_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["signer"], "cli-human")

        # 4. --resume: freshness gate passes → REAL deliver step (Cluster C:
        #    PLAN audit commit → deliver spawn → scope 闸 → eval 门 → QA
        #    round-1 baseline) → the REAL qa_pending handler (Cluster D)
        #    dispatches the QA spawn, which has NO canned verdict here —
        #    fail-closed into the recorded deliver_gate_hard_fail pause
        #    (rc10), with the deliver advance PERSISTED behind it (the full
        #    QA→ship milestone is test_flow_cli.OfflineMilestoneTests).
        rc, out = run_cli(base + ["--resume"])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("deliver_gate_hard_fail", out)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["state"], "halted")
        self.assertEqual(st["halt"]["halt_resume_state"], "qa_pending")
        self.assertEqual(st["in_flight_op"]["role"], "qa")
        self.assertEqual(st["signoff_ref"], "signoff.json")
        # The engine PLAN audit commit precedes the deliver commit.
        import subprocess as _sp
        log = _sp.run(["git", "-C", self.repo, "log", "--format=%s"],
                      capture_output=True, text=True, check=True).stdout
        subjects = log.strip().splitlines()
        self.assertEqual(len(subjects), 3)  # deliver, PLAN audit, init
        self.assertIn("feat", subjects[0])
        self.assertIn("docs(flow): PLAN audit commit", subjects[1])
        # QA round-1 baseline recorded off the clean delivered HEAD.
        head = _sp.run(["git", "-C", self.repo, "rev-parse", "HEAD"],
                       capture_output=True, text=True, check=True).stdout
        self.assertEqual(st["qa_round_baseline"]["head_oid"], head.strip())
        self.assertTrue(st["pre_deliver_baseline"])
        # Eval evidence captured under the run home; audit chain stays green.
        eval_runs = [e for e in self.audit_events_cli()
                     if e.get("type") == "flow_eval_run"]
        self.assertEqual([e["payload"]["ok"] for e in eval_runs], [True])
        ledger_path = os.path.join(self.run_dir, "audit",
                                   "flow-cli-b-1.jsonl")
        self.assertTrue(audit_log.verify_chain(ledger_path).ok)

    def audit_events_cli(self) -> list:
        path = os.path.join(self.run_dir, "audit", "flow-cli-b-1.jsonl")
        return list(audit_log.read_events(path))


if __name__ == "__main__":
    unittest.main()
