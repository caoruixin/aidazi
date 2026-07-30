"""Flow-orchestration G1 tests for charter_validator (stdlib unittest; no extra deps).

Covers (docs/plans/flow-orchestration/PLAN.md §6 cluster G1):
  * LEGACY-UNCHANGED GOLDEN — a charter WITHOUT orchestration_mode produces an
    IDENTICAL validation report to the pre-flow validator. Proof construction:
    (a) the pre-flow validator rendered the exact fixed OK string for the valid
        legacy fixture (the pre-existing suite pinned ok + 0 warnings, and the
        render format is untouched) — we pin that exact render;
    (b) every legacy fixture is validated and asserted to fire ZERO flow-family
        rules (the only new rules this cluster adds), so the legacy issue stream
        is the pre-flow issue stream;
    (c) the ENTIRE pre-existing test_charter_validator.py suite still runs
        unmodified — its pass/fail + rule pins are the behavioral golden.
  * discriminator four states (omitted / delivery / flow / unknown);
  * mixed-config fail BOTH directions;
  * qa + plan_review independence matrix (ERROR level, no WARN tier);
  * write_allowlist shape checks;
  * FLOW_MANDATORY_CHECKPOINTS content pin (drift guard) + the 4 bypass shapes
    against the FLOW tuple (and non-firing against the delivery tuple);
  * flow loop bounds + plan-signoff-required;
  * §5.3-bis role-wiring drift guards (descriptor registry ↔ validator ↔
    effective_role_config ↔ skills_preflight ↔ load_sizer ↔
    context_budget_report ↔ skill-catalog schema ↔ control-plane forbid ↔
    flow-loop.md §4.3 ↔ flow-checkpoint-decision enum);
  * the shipped flow charter template validates clean.
"""

import copy
import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_VALIDATORS_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_VALIDATORS_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_VALIDATORS_DIR, _ENGINE_KIT_DIR,
           os.path.join(_ENGINE_KIT_DIR, "orchestrator")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import yaml  # noqa: E402

import charter_validator as cv  # noqa: E402
import effective_role_config as erc  # noqa: E402

FIXTURES = os.path.join(_TESTS_DIR, "fixtures")
FLOW_TEMPLATE = os.path.join(_REPO_ROOT, "templates", "flow",
                             "mission-charter.flow.yaml")

#: Every rule id this cluster ADDED. A legacy charter must never fire any of them.
FLOW_RULE_FAMILY = frozenset({
    "orchestration_mode_invalid",
    "flow_tooling_exclusivity",
    "flow_tooling_missing",
    "flow_independence",
    "qa_write_allowlist",
    "qa_do_not_touch_required",
    "flow_read_only_role",
    "flow_loop_bounds",
    "flow_plan_signoff_required",
    "flow_role_needs_coding_agent",
})

EXPECTED_FLOW_CHECKPOINTS = (
    "mission_start",
    "plan_review_nonconvergence",
    "plan_signoff",
    "scope_deviation",
    "forbidden_list_redline",
    "deliver_gate_hard_fail",
    "qa_triage_deadlock",
    "qa_round_cap_exceeded",
    "flow_ship_signoff",
)


def _fixture(name: str) -> str:
    return os.path.join(FIXTURES, name)


def _load_yaml(path: str):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _flow_charter() -> dict:
    """A minimal, semantically-clean flow charter (independent of the template)."""
    return {
        "orchestration_mode": "flow",
        "mission": {"id": "FLOW-T-001", "goal": "test goal"},
        "autonomy": {
            "level": "human_in_the_loop",
            "approved_scope": {"explicitly_out_of_scope": []},
            "auto_pass_rules": {"clean_pass_auto_advance": False},
        },
        "budget": {"max_fix_rounds_total": 3, "max_wall_clock_minutes": 60},
        "tooling": {
            "plan": {"agent_kind": "claude_code", "model": "claude-opus-4-8"},
            "plan_review": {"agent_kind": "codex", "model": "gpt-5.6-sol"},
            "deliver": {"agent_kind": "claude_code", "model": "claude-opus-4-8"},
            "qa": {"agent_kind": "codex", "model": "gpt-5.6-terra",
                   "write_allowlist": ["e2e/**", "docs/qa-reports/**"],
                   "do_not_touch": ["src/**"],
                   "loop": {"max_rounds": 3}},
            "eval": {"cmd": "cd \"$EVAL_REPO_DIR\" && pytest -q",
                     "timeout_seconds": 300},
        },
        "mandatory_checkpoints_added": [],
    }


class LegacyUnchangedGoldenTests(unittest.TestCase):
    """A mode-less charter validates byte-identically to the pre-flow validator."""

    def test_valid_legacy_charter_renders_exact_pre_flow_ok(self):
        report = cv.validate_file(_fixture("valid-charter.yaml"))
        self.assertTrue(report.ok)
        # The EXACT pre-flow render for a clean charter (the pre-existing suite
        # pinned ok + no warnings; the render format is untouched by G1).
        self.assertEqual(
            report.render(),
            "charter_validator: OK — structurally valid, no semantic violations."
            "\n0 error(s), 0 warning(s).")

    def test_no_legacy_fixture_fires_any_flow_rule(self):
        # Every charter fixture in the pre-existing corpus — valid AND invalid —
        # must produce a report whose rule stream contains NO flow-family rule:
        # the legacy issue stream is exactly the pre-flow issue stream.
        skip_prefixes = ("valid-campaign-plan", "invalid-campaign-plan",
                         "empty-campaign-plan", "valid-stanza", "invalid-stanza",
                         "connectors-registry", "model-registry",
                         "skill-catalog")
        for name in sorted(os.listdir(FIXTURES)):
            if not name.endswith((".yaml", ".yml")):
                continue
            if name.startswith(skip_prefixes):
                continue
            report = cv.validate_file(_fixture(name))
            fired = report.rules_fired & FLOW_RULE_FAMILY
            self.assertFalse(
                fired, f"legacy fixture {name} fired flow rules {sorted(fired)}")

    def test_absent_mode_is_delivery_with_delivery_checkpoints(self):
        self.assertEqual(cv._orchestration_mode({}), cv.MODE_DELIVERY)
        self.assertIs(cv.CHECKPOINTS_BY_MODE[cv.MODE_DELIVERY],
                      cv.MANDATORY_CHECKPOINTS)

    def test_frozen_6d6e979_oracle_reports_byte_identical(self):
        # Codex G1-R1 P0-4: the DURABLE legacy oracle. fixtures/legacy_golden/
        # holds the FULL rendered validation report of the charter_validator AT
        # COMMIT 6d6e979 (the pre-G1 tree, captured via `git archive 6d6e979` +
        # running that tree's CLI over its own fixture corpus — 19 charters).
        # The CURRENT validator must reproduce every report BYTE-FOR-BYTE
        # (render() + the CLI's trailing newline). Regenerating these fixtures
        # from a NEWER tree would defeat the oracle — never do it.
        golden_dir = os.path.join(FIXTURES, "legacy_golden")
        reports = sorted(n for n in os.listdir(golden_dir)
                         if n.endswith(".report.txt"))
        self.assertEqual(len(reports), 19)  # the frozen 19-charter corpus
        for name in reports:
            fixture = name[:-len(".report.txt")]
            with open(os.path.join(golden_dir, name), encoding="utf-8") as fh:
                expected = fh.read()
            got = cv.validate_file(_fixture(fixture)).render() + "\n"
            self.assertEqual(
                got, expected,
                f"legacy report for {fixture} drifted from the 6d6e979 oracle")

    def test_delivery_role_metadata_matches_pre_flow_constants(self):
        # The registry-derived delivery sets ARE the pre-flow literals.
        self.assertEqual(cv._VERDICT_ROLES,
                         frozenset({"research", "deliver", "review", "acceptance"}))
        self.assertEqual(cv._JUDGMENT_ROLES, frozenset({"acceptance", "research"}))
        self.assertEqual(erc.read_only_default_charter_keys("delivery"),
                         frozenset({"review", "acceptance"}))
        self.assertEqual(erc.coding_agent_charter_keys("delivery"),
                         frozenset({"dev"}))


class DiscriminatorFourStateTests(unittest.TestCase):
    def test_omitted_is_delivery_and_passes(self):
        report = cv.validate_file(_fixture("valid-charter.yaml"))
        self.assertTrue(report.ok)

    def test_explicit_delivery_passes_identically(self):
        charter = _load_yaml(_fixture("valid-charter.yaml"))
        base = cv.validate_charter(copy.deepcopy(charter))
        charter["orchestration_mode"] = "delivery"
        explicit = cv.validate_charter(charter)
        self.assertTrue(explicit.ok)
        # Codex G1-R1 P2-b: pin FULL render equality (messages + paths), not
        # just the rule-id streams — explicit delivery is byte-identical.
        self.assertEqual(base.render(), explicit.render())

    def test_explicit_flow_passes(self):
        report = cv.validate_charter(_flow_charter())
        self.assertTrue(report.ok, report.render())

    def test_unknown_mode_fails_closed_both_layers(self):
        charter = _flow_charter()
        charter["orchestration_mode"] = "hybrid"
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("orchestration_mode_invalid", report.rules_fired)
        self.assertIn("structural", report.rules_fired)  # schema enum rejects too
        # Strictest posture: the union checkpoint tuple is selected.
        self.assertEqual(
            set(cv.CHECKPOINTS_BY_MODE[cv.MODE_UNKNOWN]),
            set(cv.MANDATORY_CHECKPOINTS) | set(cv.FLOW_MANDATORY_CHECKPOINTS))


class MixedConfigTests(unittest.TestCase):
    def test_flow_charter_with_legacy_dev_key_fails(self):
        charter = _flow_charter()
        charter["tooling"]["dev"] = {"agent_kind": "claude_code"}
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_tooling_exclusivity", report.rules_fired)
        self.assertIn("structural", report.rules_fired)  # schema not-required guard

    def test_legacy_charter_with_flow_qa_key_fails(self):
        charter = _load_yaml(_fixture("valid-charter.yaml"))
        charter["tooling"]["qa"] = {
            "agent_kind": "codex", "model": "m", "write_allowlist": ["x/**"]}
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_tooling_exclusivity", report.rules_fired)
        self.assertIn("structural", report.rules_fired)

    def test_flow_charter_missing_required_key_fails(self):
        charter = _flow_charter()
        del charter["tooling"]["plan_review"]
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_tooling_missing", report.rules_fired)

    def test_flow_semantic_checks_fire_without_schema_layer(self):
        # validate_semantics alone (no structural pass) still enforces the flow
        # surface — the fail-closed bare-call path.
        charter = _flow_charter()
        charter["tooling"]["dev"] = {"agent_kind": "claude_code"}
        report = cv.Report()
        cv.validate_semantics(charter, report)
        self.assertIn("flow_tooling_exclusivity", report.rules_fired)


class QaIndependenceMatrixTests(unittest.TestCase):
    def _validate(self, mutate):
        charter = _flow_charter()
        mutate(charter)
        return cv.validate_charter(charter)

    def test_same_model_same_harness_errors(self):
        def m(c):
            c["tooling"]["qa"]["agent_kind"] = "claude_code"
            c["tooling"]["qa"]["model"] = "claude-opus-4-8"
        report = self._validate(m)
        self.assertFalse(report.ok)
        self.assertIn("flow_independence", report.rules_fired)

    def test_same_harness_different_model_errors(self):
        # The plan's no-WARN rule: harness sameness ALONE is an ERROR.
        def m(c):
            c["tooling"]["qa"]["agent_kind"] = "claude_code"
            c["tooling"]["qa"]["model"] = "claude-sonnet-4-6"
        report = self._validate(m)
        self.assertFalse(report.ok)
        self.assertIn("flow_independence", report.rules_fired)

    def test_same_model_different_harness_errors(self):
        def m(c):
            c["tooling"]["qa"]["model"] = c["tooling"]["deliver"]["model"]
        report = self._validate(m)
        self.assertFalse(report.ok)
        self.assertIn("flow_independence", report.rules_fired)

    def test_both_distinct_passes(self):
        report = cv.validate_charter(_flow_charter())
        self.assertNotIn("flow_independence", report.rules_fired)
        self.assertTrue(report.ok, report.render())

    def test_missing_model_is_unprovable_error(self):
        def m(c):
            del c["tooling"]["qa"]["model"]
        report = self._validate(m)
        self.assertFalse(report.ok)
        self.assertIn("flow_independence", report.rules_fired)

    def test_missing_harness_is_unprovable_error(self):
        def m(c):
            del c["tooling"]["plan_review"]["agent_kind"]
        report = self._validate(m)
        self.assertFalse(report.ok)
        self.assertIn("flow_independence", report.rules_fired)

    def test_plan_review_vs_plan_pair_is_checked(self):
        def m(c):
            c["tooling"]["plan_review"]["agent_kind"] = "claude_code"
            c["tooling"]["plan_review"]["model"] = "claude-opus-4-8"
        report = self._validate(m)
        self.assertFalse(report.ok)
        errs = [i for i in report.errors if i.rule == "flow_independence"]
        self.assertTrue(any("plan_review" in i.message for i in errs))


class AllowlistShapeTests(unittest.TestCase):
    def _validate(self, allowlist=None, do_not_touch=None, drop=False):
        charter = _flow_charter()
        if drop:
            del charter["tooling"]["qa"]["write_allowlist"]
        elif allowlist is not None:
            charter["tooling"]["qa"]["write_allowlist"] = allowlist
        if do_not_touch is not None:
            charter["tooling"]["qa"]["do_not_touch"] = do_not_touch
        return cv.validate_charter(charter)

    def test_missing_allowlist_errors(self):
        report = self._validate(drop=True)
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_empty_allowlist_errors(self):
        report = self._validate(allowlist=[])
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_star_star_glob_errors(self):
        for bad in ("**", "*", "/", ".", "./**", "/**"):
            report = self._validate(allowlist=[bad])
            self.assertIn("qa_write_allowlist", report.rules_fired,
                          f"glob {bad!r} must be rejected")

    def test_overlap_with_do_not_touch_errors(self):
        report = self._validate(allowlist=["src/**", "e2e/**"],
                                do_not_touch=["src/**"])
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_good_allowlist_passes(self):
        report = self._validate(
            allowlist=["e2e/**", "playwright.config.*", "docs/qa-reports/**"])
        self.assertNotIn("qa_write_allowlist", report.rules_fired)

    # ---- Codex G1-R1 P0-1: DECLARED-surface semantic intersection ----------
    def test_allowlist_over_declared_do_not_touch_tree_rejected(self):
        # ["src/**"] with src DECLARED protected (do_not_touch) — the P0 case.
        report = self._validate(allowlist=["src/**", "e2e/**"],
                                do_not_touch=["src/**"])
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_textually_different_but_overlapping_globs_rejected(self):
        # src/app/** ⊂ src/** — string equality would miss it; the witness-based
        # containment intersection must not.
        report = self._validate(allowlist=["src/app/**"],
                                do_not_touch=["src/**"])
        self.assertFalse(report.ok)
        errs = [i for i in report.errors if i.rule == "qa_write_allowlist"]
        self.assertTrue(any("src/app/**" in i.message for i in errs))
        # ... and the reverse direction (allowlist broader than the protected).
        report2 = self._validate(allowlist=["src/**"],
                                 do_not_touch=["src/app/**"])
        self.assertIn("qa_write_allowlist", report2.rules_fired)

    def test_allowlist_intersecting_quickfix_baseline_surface_rejected(self):
        # schemas/** hits the quickfix policy's **/schemas/** contract surface.
        report = self._validate(allowlist=["schemas/**"])
        self.assertFalse(report.ok)
        errs = [i for i in report.errors if i.rule == "qa_write_allowlist"]
        self.assertTrue(any("contract_schemas" in i.message for i in errs))

    def test_allowlist_intersecting_flow_artifact_surfaces_rejected(self):
        for glob in ("docs/plans/**", ".orchestrator/flow/state/**"):
            report = self._validate(allowlist=[glob])
            self.assertIn("qa_write_allowlist", report.rules_fired,
                          f"{glob!r} must hit a flow artifact surface")

    def test_unsafe_glob_grammar_rejected(self):
        # Outside the quickfix safe subset ⇒ unenforceable ⇒ fail-closed ERROR.
        report = self._validate(allowlist=["src/{a,b}/**"])
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_disjoint_test_dir_allowlist_accepted(self):
        # The template's own allowlist shape stays valid against the full
        # declared baseline (quickfix policy + flow surfaces + do_not_touch).
        report = self._validate(
            allowlist=["e2e/**", "playwright.config.*", "scripts/verify/**",
                       "docs/qa-reports/**"],
            do_not_touch=["src/**"])
        self.assertNotIn("qa_write_allowlist", report.rules_fired)
        self.assertTrue(report.ok, report.render())

    # ---- Codex G1-R2 P0-1: required declared functional surface + complete
    # intersection (UNMASKED negatives — no test declares src/** unless the
    # scenario is about src/**). ----------------------------------------------
    def test_do_not_touch_omitted_errors_both_layers(self):
        charter = _flow_charter()
        del charter["tooling"]["qa"]["do_not_touch"]
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("qa_do_not_touch_required", report.rules_fired)
        self.assertIn("structural", report.rules_fired)  # schema required too

    def test_do_not_touch_empty_errors(self):
        report = self._validate(do_not_touch=[])
        self.assertFalse(report.ok)
        self.assertIn("qa_do_not_touch_required", report.rules_fired)

    def test_do_not_touch_required_fires_without_schema_layer(self):
        charter = _flow_charter()
        del charter["tooling"]["qa"]["do_not_touch"]
        report = cv.Report()
        cv.validate_semantics(charter, report)
        self.assertIn("qa_do_not_touch_required", report.rules_fired)

    def test_allowlist_src_vs_declared_src_rejected_by_intersection(self):
        # The R2 P0 scenario, unmasked: the declared functional surface is the
        # ONLY reason src/** is rejected — and it must be (complete intersection).
        report = self._validate(allowlist=["src/**"], do_not_touch=["src/**"])
        self.assertFalse(report.ok)
        self.assertIn("qa_write_allowlist", report.rules_fired)

    def test_crossing_star_patterns_rejected(self):
        # src/a* × src/*b share src/ab — the R1 witness heuristic missed this;
        # the complete intersection must not.
        report = self._validate(allowlist=["src/a*"], do_not_touch=["src/*b"])
        self.assertFalse(report.ok)
        errs = [i for i in report.errors if i.rule == "qa_write_allowlist"]
        self.assertTrue(any("src/a*" in i.message for i in errs), report.render())


class GlobIntersectUnitTests(unittest.TestCase):
    """Codex G1-R2 P0-1: proof tests for the COMPLETE safe-subset glob
    intersection (_globs_intersect — segment/character product automaton)."""

    CASES = (
        ("src/a*", "src/*b", True),        # crossing stars: witness src/ab
        ("src/**", "docs/**", False),      # disjoint anchored trees
        ("**/x.py", "src/**", True),       # witness src/x.py
        ("src/app.py", "src/*", True),     # literal vs star
        ("src/app.py", "docs/*", False),   # literal vs star, disjoint
        ("src/app.py", "src/app.py", True),
        ("src/app.py", "src/app.js", False),
        ("src/**", "src/**", True),
        ("src/app/**", "src/**", True),    # containment
        ("src/**", "src/app/**", True),    # containment, reverse
        ("a/**/b", "a/b", True),           # '**' matching zero segments
        ("a/**/b", "a/x/y/b", True),       # '**' matching many segments
        ("a/**/b", "a/x/c", False),
        ("src/a?c", "src/abc", True),      # '?' one char
        ("src/a?c", "src/abbc", False),
        ("docs/qa-reports/**", "docs/plans/**", False),
    )

    def test_intersection_decision_matrix(self):
        for a, b, want in self.CASES:
            self.assertEqual(cv._globs_intersect(a, b), want, f"{a!r} × {b!r}")
            # Intersection is symmetric.
            self.assertEqual(cv._globs_intersect(b, a), want, f"{b!r} × {a!r}")


class FlowReadOnlyRoleTests(unittest.TestCase):
    """Codex G1-R1 P0-2: plan/plan_review sandbox pinned read_only — schema
    const AND validator ERROR backstop."""

    def test_workspace_write_rejected_both_layers(self):
        for role in ("plan", "plan_review"):
            charter = _flow_charter()
            charter["tooling"][role]["sandbox"] = "workspace_write"
            report = cv.validate_charter(charter)
            self.assertFalse(report.ok)
            self.assertIn("flow_read_only_role", report.rules_fired,
                          f"{role}: semantic backstop must fire")
            self.assertIn("structural", report.rules_fired,
                          f"{role}: schema const must fire")

    def test_semantic_backstop_fires_without_schema_layer(self):
        charter = _flow_charter()
        charter["tooling"]["plan_review"]["sandbox"] = "workspace_write"
        report = cv.Report()
        cv.validate_semantics(charter, report)
        self.assertIn("flow_read_only_role", report.rules_fired)

    def test_explicit_read_only_passes(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["sandbox"] = "read_only"
        charter["tooling"]["plan_review"]["sandbox"] = "read_only"
        report = cv.validate_charter(charter)
        self.assertNotIn("flow_read_only_role", report.rules_fired)
        self.assertTrue(report.ok, report.render())

    def test_writer_roles_keep_workspace_write(self):
        charter = _flow_charter()
        charter["tooling"]["deliver"]["sandbox"] = "workspace_write"
        charter["tooling"]["qa"]["sandbox"] = "workspace_write"
        report = cv.validate_charter(charter)
        self.assertNotIn("flow_read_only_role", report.rules_fired)
        self.assertTrue(report.ok, report.render())


class FlowCheckpointTupleTests(unittest.TestCase):
    def test_flow_tuple_content_pinned(self):
        # DRIFT GUARD: the 9 flow MANDATORY_CHECKPOINTS are a canonical contract
        # (process/flow-loop.md §4.3); any change is a reviewed governance event.
        self.assertEqual(cv.FLOW_MANDATORY_CHECKPOINTS, EXPECTED_FLOW_CHECKPOINTS)
        self.assertEqual(len(cv.FLOW_MANDATORY_CHECKPOINTS), 9)

    def test_checkpoints_by_mode_wiring(self):
        self.assertIs(cv.CHECKPOINTS_BY_MODE["delivery"], cv.MANDATORY_CHECKPOINTS)
        self.assertIs(cv.CHECKPOINTS_BY_MODE["flow"], cv.FLOW_MANDATORY_CHECKPOINTS)


class FlowBypassShapeTests(unittest.TestCase):
    """The 4 §1.7-D bypass shapes against the FLOW tuple (agent_tooling allows
    extra keys, so tooling.plan hosts the enumeration/disable shapes without a
    structural error — the semantic scan is what must catch them)."""

    def test_omitted_flow_checkpoint_fails(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["mandatory_checkpoints"] = ["mission_start"]
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("checkpoint_omitted", report.rules_fired)
        missing = [i.message for i in report.errors
                   if i.rule == "checkpoint_omitted"]
        self.assertTrue(any("flow_ship_signoff" in m for m in missing))

    def test_emptied_flow_checkpoint_section_fails(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["mandatory_checkpoints"] = []
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("checkpoint_emptied", report.rules_fired)

    def test_disabled_flow_checkpoint_fails(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["flow_ship_signoff"] = {"enabled": False}
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("checkpoint_disabled", report.rules_fired)

    def test_overridden_fails(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["auto_confirm_if_clean"] = True
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("checkpoint_overridden", report.rules_fired)

    def test_flow_id_not_guarded_under_delivery_tuple(self):
        # Non-vacuity of the parameterization: a FLOW-only id is NOT a guarded
        # key for a legacy charter (the delivery tuple governs there).
        charter = _load_yaml(_fixture("valid-charter.yaml"))
        charter["tooling"]["dev"]["flow_ship_signoff"] = {"enabled": False}
        report = cv.validate_charter(charter)
        self.assertNotIn("checkpoint_disabled", report.rules_fired)


class FlowLoopBoundsTests(unittest.TestCase):
    def test_bool_max_rounds_rejected(self):
        charter = _flow_charter()
        charter["tooling"]["qa"]["loop"]["max_rounds"] = True
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_loop_bounds", report.rules_fired)

    def test_over_cap_max_rounds_rejected(self):
        charter = _flow_charter()
        charter["tooling"]["qa"]["loop"]["max_rounds"] = 4
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_loop_bounds", report.rules_fired)

    def test_zero_threshold_rejected(self):
        charter = _flow_charter()
        charter["tooling"]["plan_review"]["nonconvergence_review_threshold"] = 0
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_loop_bounds", report.rules_fired)

    def test_valid_bounds_pass(self):
        charter = _flow_charter()
        charter["tooling"]["plan_review"]["nonconvergence_review_threshold"] = 8
        report = cv.validate_charter(charter)
        self.assertNotIn("flow_loop_bounds", report.rules_fired)


class PlanSignoffRequiredTests(unittest.TestCase):
    def test_clean_pass_auto_advance_true_rejected(self):
        charter = _flow_charter()
        charter["autonomy"]["auto_pass_rules"]["clean_pass_auto_advance"] = True
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_plan_signoff_required", report.rules_fired)

    def test_false_or_absent_passes(self):
        report = cv.validate_charter(_flow_charter())
        self.assertNotIn("flow_plan_signoff_required", report.rules_fired)
        charter = _flow_charter()
        del charter["autonomy"]["auto_pass_rules"]["clean_pass_auto_advance"]
        report = cv.validate_charter(charter)
        self.assertNotIn("flow_plan_signoff_required", report.rules_fired)


class FlowCapabilityGateTests(unittest.TestCase):
    def test_flow_verdict_role_below_floor_errors(self):
        # A flow verdict role on a sub-medium structured-output model trips the
        # SAME floor legacy verdict roles do (registry consumption, no evasion).
        charter = _flow_charter()
        charter["tooling"]["plan_review"] = {
            "agent_kind": "headless", "harness": "headless",
            "provider": "deepseek", "model": "deepseek-weak"}
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("structured_output_floor", report.rules_fired)

    def test_flow_deliver_needs_coding_agent(self):
        charter = _flow_charter()
        charter["tooling"]["deliver"] = {
            "agent_kind": "headless", "harness": "headless",
            "provider": "deepseek", "model": "deepseek-v4-pro"}
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_role_needs_coding_agent", report.rules_fired)

    def test_flow_qa_needs_coding_agent(self):
        charter = _flow_charter()
        charter["tooling"]["qa"].update({
            "agent_kind": "headless", "harness": "headless",
            "provider": "deepseek", "model": "deepseek-v4-pro"})
        report = cv.validate_charter(charter)
        self.assertFalse(report.ok)
        self.assertIn("flow_role_needs_coding_agent", report.rules_fired)


class RoleWiringDriftGuardTests(unittest.TestCase):
    """§5.3-bis: every wired surface tracks the descriptor registry."""

    def test_descriptor_registry_flow_surface(self):
        flow = erc.ROLE_DESCRIPTORS_BY_MODE["flow"]
        self.assertEqual([d.charter_key for d in flow],
                         ["plan", "plan_review", "deliver", "qa"])
        self.assertEqual([d.role for d in flow],
                         ["flow_plan", "flow_plan_review", "flow_deliver", "flow_qa"])
        self.assertEqual(erc.FLOW_ROLE_BY_CHARTER_KEY,
                         {"plan": "flow_plan", "plan_review": "flow_plan_review",
                          "deliver": "flow_deliver", "qa": "flow_qa"})
        # Flow role metadata: all four are verdict roles; the two checkers are
        # judgment roles; plan/plan_review default read-only; deliver+qa need a
        # coding agent.
        self.assertEqual(erc.verdict_charter_keys("flow"),
                         frozenset({"plan", "plan_review", "deliver", "qa"}))
        self.assertEqual(erc.judgment_charter_keys("flow"),
                         frozenset({"plan_review", "qa"}))
        self.assertEqual(erc.read_only_default_charter_keys("flow"),
                         frozenset({"plan", "plan_review"}))
        self.assertEqual(erc.coding_agent_charter_keys("flow"),
                         frozenset({"deliver", "qa"}))

    def test_unknown_mode_fails_closed_in_registry(self):
        with self.assertRaises(erc.EffectiveConfigError):
            erc.role_descriptors("hybrid")

    def test_load_sizer_flow_roles_wired(self):
        import load_sizer as ls
        internal = tuple(erc.FLOW_CHARTER_KEY_BY_ROLE)
        self.assertEqual(set(ls.FLOW_ROLES), set(internal))
        for role in ls.FLOW_ROLES:
            self.assertIn(role, ls.ROLE_COLD_START)
            self.assertIn(role, ls.ROLES)
            self.assertIn(role, ls.DYNAMIC_COLDSTART)
            # G3 REAL sets: the trio prefix + the role's card under
            # role-cards/flow/ + its compact-prompt template mirror under
            # templates/flow/; deliberately small (PLAN §5.1), and NO root
            # may be missing (a missing mandatory root is a non-waivable
            # budget anomaly).
            roots = ls.role_cold_start_roots(role)
            self.assertEqual(roots[:len(ls.GOVERNANCE_TRIO)],
                             list(ls.GOVERNANCE_TRIO))
            extras = roots[len(ls.GOVERNANCE_TRIO):]
            self.assertTrue(extras, f"{role}: G3 must fill the real set")
            cards = [p for p, purpose in extras
                     if purpose == "role_card"
                     and p.startswith("role-cards/flow/")]
            self.assertEqual(len(cards), 1, f"{role}: exactly one flow card")
            self.assertTrue(
                any(p.startswith("templates/flow/compact-")
                    for p, _ in extras),
                f"{role}: compact-prompt template mirror missing")
            self.assertLessEqual(len(extras), 3,
                                 f"{role}: cold-start set must stay small")
            sized = ls.size_load_set(roots, repo_root=ls.REPO_ROOT_DEFAULT)
            self.assertEqual(sized["missing"], [])
            self.assertGreater(sized["total_bytes"], 0)

    def test_context_budget_flow_entries_and_baseline(self):
        import context_budget_report as cbr
        keys = {e["key"] for e in cbr.BUDGET_ENTRIES}
        for role in ("flow_plan", "flow_plan_review", "flow_deliver", "flow_qa"):
            self.assertIn(role, keys)
        baseline, issue = cbr._load_baseline(cbr.BASELINE_PATH_DEFAULT)
        self.assertIsNone(issue)
        bkeys = {e["key"] for e in baseline["entries"]}
        for role in ("flow_plan", "flow_plan_review", "flow_deliver", "flow_qa"):
            self.assertIn(role, bkeys)

    def test_skills_preflight_routes_flow_roles(self):
        import skills_preflight as sp
        self.assertEqual(sp._FLOW_CHARTER_ROLES,
                         tuple(erc.FLOW_ROLE_BY_CHARTER_KEY))
        flow = _flow_charter()
        self.assertEqual(sp._routed_roles(flow),
                         ["plan", "plan_review", "deliver", "qa"])
        legacy = _load_yaml(_fixture("valid-charter.yaml"))
        self.assertEqual(sp._routed_roles(legacy),
                         ["research", "deliver", "dev", "review", "acceptance"])

    def test_skill_catalog_schema_role_defaults_has_flow_keys(self):
        path = os.path.join(_REPO_ROOT, "schemas", "skill-catalog.schema.json")
        with open(path, encoding="utf-8") as fh:
            schema = json.load(fh)
        props = set(schema["properties"]["role_defaults"]["properties"])
        self.assertLessEqual(
            {"flow_plan", "flow_plan_review", "flow_deliver", "flow_qa"}, props)
        self.assertLessEqual(
            {"research", "deliver", "dev", "code_reviewer", "acceptance"}, props)

    def test_control_plane_forbids_flow_loop_doc(self):
        import control_plane_validator as cpv
        self.assertIn("aidazi/process/flow-loop.md",
                      cpv.FORBIDDEN_DEFAULT_PATTERNS)

    def test_flow_loop_doc_names_all_nine_checkpoints(self):
        # Doc ↔ code lockstep: process/flow-loop.md §4.3 is the canonical home.
        path = os.path.join(_REPO_ROOT, "process", "flow-loop.md")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("§4.3", text)
        for ckpt in cv.FLOW_MANDATORY_CHECKPOINTS:
            self.assertIn(f"`{ckpt}`", text,
                          f"flow-loop.md §4.3 must define {ckpt}")
        # Engine-runtime checkpoints documented too.
        self.assertIn("`inflight_recovery`", text)
        self.assertIn("`qa_allowlist_violation`", text)

    def test_checkpoint_decision_enum_matches_tuple(self):
        path = os.path.join(_REPO_ROOT, "schemas", "flow",
                            "flow-checkpoint-decision.schema.json")
        with open(path, encoding="utf-8") as fh:
            schema = json.load(fh)
        enum = schema["properties"]["checkpoint_id"]["enum"]
        self.assertEqual(
            set(enum),
            set(cv.FLOW_MANDATORY_CHECKPOINTS)
            | {"inflight_recovery", "qa_allowlist_violation"})

    def test_model_registry_has_flow_template_models(self):
        registry = cv.load_model_registry()
        models = {rec.get("model") for rec in registry["models"].values()}
        self.assertIn("gpt-5.6-sol", models)
        self.assertIn("gpt-5.6-terra", models)


class EffectiveRoleConfigFlowAliasTests(unittest.TestCase):
    def test_charter_key_normalizes_to_flow_role(self):
        cfg = erc.resolve_role_config(_flow_charter(), "plan",
                                      framework_root=_REPO_ROOT)
        self.assertEqual(cfg.role, "flow_plan")
        # G3: registry role_defaults for flow_plan resolve through the
        # flow_* alias (PLAN §5.1 defaults, in registry order).
        self.assertEqual([s.id for s in cfg.skills],
                         ["writing-plans", "brainstorming",
                          "architecture-decision-records"])

    def test_internal_flow_key_accepted_too(self):
        cfg = erc.resolve_role_config(_flow_charter(), "flow_qa",
                                      framework_root=_REPO_ROOT)
        self.assertEqual(cfg.role, "flow_qa")

    def test_unknown_role_on_flow_charter_fails_closed(self):
        with self.assertRaises(erc.EffectiveConfigError):
            erc.resolve_role_config(_flow_charter(), "dev",
                                    framework_root=_REPO_ROOT)

    def test_unresolvable_flow_skill_fails_closed(self):
        charter = _flow_charter()
        charter["tooling"]["plan"]["skills"] = ["no-such-skill-xyz"]
        with self.assertRaises(erc.EffectiveConfigError):
            erc.resolve_role_config(charter, "plan", framework_root=_REPO_ROOT)

    def test_legacy_resolution_unchanged(self):
        legacy = _load_yaml(_fixture("valid-charter.yaml"))
        cfg = erc.resolve_role_config(legacy, "review", framework_root=_REPO_ROOT)
        self.assertEqual(cfg.role, "code_reviewer")


class FlowTemplateTests(unittest.TestCase):
    def test_shipped_flow_template_validates_clean(self):
        report = cv.validate_file(FLOW_TEMPLATE)
        self.assertTrue(report.ok, report.render())
        self.assertEqual(len(report.warnings), 0, report.render())

    def test_template_declares_flow_surface(self):
        charter = _load_yaml(FLOW_TEMPLATE)
        self.assertEqual(charter["orchestration_mode"], "flow")
        self.assertEqual(
            sorted(charter["tooling"]),
            sorted(["plan", "plan_review", "deliver", "qa", "eval"]))
        wl = charter["tooling"]["qa"]["write_allowlist"]
        self.assertIn("e2e/**", wl)
        self.assertNotIn("subsprint_sequence",
                         charter["autonomy"]["approved_scope"])


if __name__ == "__main__":
    unittest.main()
