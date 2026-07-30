"""Cluster D tests — flow.allowlist: per-round QA baseline management
(clean-tree capture, exact head_oid+symbolic_ref assertions rejecting
backward reset / rewritten history / detached HEAD / same-OID branch switch),
the engine-injected report-dir glob, the narrow flow-engine-state protected
set, effective-allowlist resolution, and the quickfix-guard write gate over
REAL temp git repos (tracked edit / untracked file / unexpected commit /
report-dir writes / protected surfaces). Hermetic — no engine drive, a
minimal engine stub carries repo/run/charter/state."""

import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from flow import allowlist  # noqa: E402
from flow.state import (  # noqa: E402
    FlowHardFail, FlowState, workspace_fingerprint)
from _flow_test_support import git, make_git_repo, qa_charter  # noqa: E402

FLOW_ID = "flow-al-1"


class _EngineStub:
    """The slice of FlowEngine the allowlist module consumes."""

    def __init__(self, repo: str, run_dir: str, charter: dict,
                 flow_id: str = FLOW_ID):
        self.repo_dir = repo
        self.run_dir = run_dir
        self.flow_id = flow_id
        self.charter = charter
        self.state = FlowState(flow_id=flow_id, requirement_snapshot={},
                               charter_hash="0" * 64)


class AllowlistTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.run_dir = os.path.join(self.tmp, "run")
        self.eng = _EngineStub(self.repo, self.run_dir, qa_charter())

    def write(self, rel: str, content: str = "x\n") -> str:
        full = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(full) or self.repo, exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        return full

    def capture(self):
        return allowlist.capture_round_baseline(self.eng)


class BaselineCaptureTests(AllowlistTestBase):
    def test_clean_tree_captures_strict_fingerprint_onto_state(self):
        fp = self.capture()
        self.assertIs(self.eng.state.qa_round_baseline, fp)
        self.assertEqual(fp.head_oid,
                         git(self.repo, "rev-parse", "HEAD").strip())
        self.assertEqual(fp.symbolic_ref, "refs/heads/main")

    def test_dirty_tree_refuses_with_paths(self):
        self.write("half.txt")
        with self.assertRaises(FlowHardFail) as ctx:
            self.capture()
        self.assertIn("CLEAN tree", ctx.exception.reason)
        self.assertIn("half.txt", ctx.exception.reason)
        self.assertIsNone(self.eng.state.qa_round_baseline)

    def test_qa_allowlisted_artifacts_are_exempt_from_the_clean_gate(self):
        # QA's legitimately-uncommitted evidence (inside the allowlist / the
        # report dir) never wedges the next round's baseline — but it IS
        # hashed into the fingerprint (full-workspace record).
        self.write("qa/notes.md", "evidence\n")
        self.write(f".orchestrator/flow/{FLOW_ID}/rounds/qa/round-01/r.md",
                   "evidence\n")
        fp = self.capture()
        clean_repo = make_git_repo(self.tmp, name="clean")
        clean_fp = workspace_fingerprint(clean_repo)
        self.assertNotEqual(fp.untracked_hash, clean_fp.untracked_hash)

    def test_detached_head_refuses(self):
        git(self.repo, "checkout", "-q", "--detach")
        with self.assertRaises(FlowHardFail) as ctx:
            self.capture()
        self.assertIn("detached", ctx.exception.reason)


class HeadBaselineAssertTests(AllowlistTestBase):
    def setUp(self):
        super().setUp()
        # baseline = a second commit so a backward reset has room to move.
        self.write("feature.txt", "v1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "feat(x): feature")
        self.capture()

    def assert_rejected(self, needle: str):
        with self.assertRaises(FlowHardFail) as ctx:
            allowlist.assert_head_equals_baseline(self.eng, when="test")
        self.assertIn(needle, ctx.exception.reason)

    def test_matching_head_passes(self):
        allowlist.assert_head_equals_baseline(self.eng, when="test")

    def test_backward_reset_rejected(self):
        git(self.repo, "reset", "--hard", "-q", "HEAD^")
        self.assert_rejected("head_oid")

    def test_rewritten_history_amend_rejected(self):
        git(self.repo, "commit", "--amend", "-q", "-m", "rewritten")
        self.assert_rejected("head_oid")

    def test_detached_head_rejected(self):
        git(self.repo, "checkout", "-q", "--detach")
        self.assert_rejected("detached")

    def test_same_oid_branch_switch_rejected(self):
        git(self.repo, "checkout", "-q", "-b", "sneaky")
        self.assert_rejected("symbolic_ref")

    def test_missing_baseline_rejected(self):
        self.eng.state.qa_round_baseline = None
        self.assert_rejected("no QA round baseline")


class GlobDerivationTests(AllowlistTestBase):
    def test_report_glob_canonical_when_run_dir_outside_repo(self):
        self.assertEqual(
            allowlist.qa_report_glob(self.eng),
            f".orchestrator/flow/{FLOW_ID}/rounds/qa/**")

    def test_report_glob_derived_when_run_dir_inside_repo(self):
        eng = _EngineStub(
            self.repo, os.path.join(self.repo, ".orchestrator", "flow",
                                    FLOW_ID),
            qa_charter())
        self.assertEqual(allowlist.qa_report_glob(eng),
                         f".orchestrator/flow/{FLOW_ID}/rounds/qa/**")
        eng2 = _EngineStub(self.repo, os.path.join(self.repo, "runhome"),
                           qa_charter())
        self.assertEqual(allowlist.qa_report_glob(eng2),
                         "runhome/rounds/qa/**")

    def test_engine_state_globs_cover_canonical_and_custom_run_dir(self):
        eng = _EngineStub(self.repo, os.path.join(self.repo, "runhome"),
                          qa_charter())
        globs = allowlist.flow_engine_state_globs(eng)
        self.assertIn(".orchestrator/flow/*/state.json", globs)
        self.assertIn(".orchestrator/flow/*/audit/**", globs)
        self.assertIn("runhome/state.json", globs)
        self.assertIn("runhome/audit/**", globs)
        # rounds/** is deliberately NOT protected (the QA report dir).
        self.assertFalse(any("rounds" in g for g in globs))

    def test_effective_allowlist_is_the_charter_list(self):
        self.assertEqual(allowlist.effective_write_allowlist(self.eng),
                         ["qa/**"])

    def test_missing_allowlist_fails_closed(self):
        eng = _EngineStub(self.repo, self.run_dir, qa_charter())
        del eng.charter["tooling"]["qa"]["write_allowlist"]
        with self.assertRaises(FlowHardFail) as ctx:
            allowlist.effective_write_allowlist(eng)
        self.assertIn("refuses to spawn QA", ctx.exception.reason)

    def test_compile_rejects_whole_repo_and_unsafe_globs(self):
        with self.assertRaises(FlowHardFail) as ctx:
            allowlist.compile_allowlist(["**"])
        self.assertIn("whole repo", ctx.exception.reason)
        with self.assertRaises(FlowHardFail) as ctx:
            allowlist.compile_allowlist(["{a,b}/**"])
        self.assertIn("safe glob subset", ctx.exception.reason)


class WriteGateTests(AllowlistTestBase):
    def setUp(self):
        super().setUp()
        self.capture()

    def test_clean_round_is_ok(self):
        res = allowlist.check_qa_writes(self.eng)
        self.assertTrue(res.ok)

    def test_write_inside_allowlist_is_ok(self):
        self.write("qa/notes.md", "observed\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertTrue(res.ok, res.detail())
        self.assertIn("qa/notes.md", res.touched)

    def test_tracked_functional_edit_is_out_of_scope_and_protected(self):
        self.write("src/app.py", "print('tampered')\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertIn("src/app.py", res.out_of_scope)
        self.assertIn(("src/app.py", "qa_do_not_touch"), res.protected_hits)

    def test_untracked_functional_file_is_out_of_scope(self):
        self.write("lib/new.py", "sneak\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertIn("lib/new.py", res.out_of_scope)

    def test_unexpected_commit_is_a_violation_even_inside_allowlist(self):
        self.write("qa/report.md", "r\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "qa should never commit")
        # Restore HEAD-tracking for the fingerprint-free guard path: the guard
        # itself counts baseline..HEAD.
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertEqual(res.unexpected_commits, 1)

    def test_report_dir_write_is_allowed_and_not_protected(self):
        self.write(f".orchestrator/flow/{FLOW_ID}/rounds/qa/round-01/r.md",
                   "evidence\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertTrue(res.ok, res.detail())

    def test_engine_state_path_is_protected(self):
        self.write(f".orchestrator/flow/{FLOW_ID}/state.json", "{}\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertIn((f".orchestrator/flow/{FLOW_ID}/state.json",
                       "flow_engine_state"), res.protected_hits)

    def test_plan_docs_are_protected(self):
        self.write("docs/plans/other/PLAN.md", "tamper\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertIn(("docs/plans/other/PLAN.md", "flow_plan_docs"),
                      res.protected_hits)

    def test_quickfix_baseline_surface_is_protected(self):
        self.write("governance/evil.md", "tamper\n")
        res = allowlist.check_qa_writes(self.eng)
        self.assertFalse(res.ok)
        self.assertIn(("governance/evil.md", "governance"),
                      res.protected_hits)

    def test_render_violation_md_carries_the_facts(self):
        self.write("src/app.py", "print('tampered')\n")
        self.write("lib/new.py", "sneak\n")
        res = allowlist.check_qa_writes(self.eng)
        md = allowlist.render_guard_violation_md(res)
        self.assertIn("src/app.py", md)
        self.assertIn("lib/new.py", md)
        self.assertIn("OUTSIDE the allowlist", md)
        self.assertIn("Protected-surface hits", md)


if __name__ == "__main__":
    unittest.main()
