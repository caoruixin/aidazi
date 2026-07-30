"""Cluster C tests — flow.deliver + flow.scope_guard: the deliver_pending
handler (entry freshness → engine PLAN audit commit → pre-deliver baseline →
deliver spawn → scope 闸 → eval 门 with one bounded retry → dirty-tree gate →
QA round-1 baseline), the PLAN-audit-commit isolation + effect-journal crash
reconciliation (redo / skip / half → inflight_recovery), the mechanical scope
gate (do_not_touch / protected surfaces / rename / untracked / gitlink /
cumulative deltas), the eval evidence + retry-with-tail path, and the `retry`
decision applier's fingerprint reconciliation. Hermetic: MockAdapter canned
verdicts (callables make REAL commits in temp git repos), injected clock; the
aidazi repo itself is never a fixture."""

import os
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR, os.path.join(_ENGINE_KIT_DIR, "audit"),
           os.path.join(_ENGINE_KIT_DIR, "validators")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log  # noqa: E402
from adapters import AdapterError, MockAdapter  # noqa: E402
from flow import deliver as flow_deliver  # noqa: E402
from flow import plan_loop, scope_guard, signoff  # noqa: E402
from flow.deliver import (  # noqa: E402
    CHECKPOINT_FORBIDDEN_LIST_REDLINE, CHECKPOINT_SCOPE_DEVIATION,
    EFFECT_PLAN_AUDIT_COMMIT, PLAN_COMMIT_AUTHOR_NAME,
    PLAN_COMMIT_SUBJECT_PREFIX, DeliverStep)
from flow.engine import (  # noqa: E402
    CHECKPOINT_DELIVER_GATE_HARD_FAIL, CHECKPOINT_INFLIGHT_RECOVERY,
    EXIT_ENDED, EXIT_PAUSED, FlowEngine)
from flow.state import (  # noqa: E402
    EFFECT_DONE, EFFECT_INTENT, STATE_DELIVER_PENDING, STATE_HALTED,
    STATE_PLAN_PENDING, STATE_QA_PENDING, FlowHardFail)
from _flow_test_support import (  # noqa: E402
    FakeClock,
    committing_deliver,
    deliver_verdict,
    flow_charter,
    git,
    make_git_repo,
    plan_verdict,
    read_state_json,
    review_verdict,
    write_decision,
    write_requirement,
)

FLOW_ID = "flow-c-1"


# =========================================================================== #
# scope_guard unit tests (temp repos, no engine).
# =========================================================================== #
class ScopeGuardTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        self.protected = scope_guard.load_flow_protected()

    def commit_file(self, rel: str, content: str = "x\n",
                    msg: str = "feat(x): change") -> str:
        full = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(full) or self.repo, exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD").strip()

    def check(self, dnt=("src/legacy/**",), base=None):
        return scope_guard.check_scope(
            self.repo, base or self.base, do_not_touch=list(dnt),
            protected=self.protected)


class ScopeGuardUnitTests(ScopeGuardTestBase):
    def test_flow_surfaces_mirror_the_validator_set(self):
        # DRIFT GUARD: the mirrored flow artifact surfaces must equal G1's
        # validator baseline (charter_validator._FLOW_PROTECTED_SURFACES).
        import charter_validator as cv
        self.assertEqual(scope_guard.FLOW_PROTECTED_SURFACES,
                         cv._FLOW_PROTECTED_SURFACES)

    def test_clean_delta_is_ok(self):
        self.commit_file("feature.txt")
        res = self.check()
        self.assertTrue(res.ok)
        self.assertEqual(res.committed, ["feature.txt"])
        self.assertEqual(res.worktree, [])

    def test_do_not_touch_hit_reports_path_and_glob(self):
        self.commit_file("src/legacy/old.py")
        res = self.check()
        self.assertFalse(res.ok)
        self.assertEqual(res.do_not_touch_hits,
                         [{"path": "src/legacy/old.py",
                           "glob": "src/legacy/**"}])
        self.assertIn("src/legacy/old.py", res.render_md())
        self.assertIn("src/legacy/**", res.render_md())

    def test_protected_surface_hit_reports_surface_id(self):
        self.commit_file("governance/evil.md")
        res = self.check()
        self.assertFalse(res.ok)
        self.assertEqual(res.protected_hits,
                         [{"path": "governance/evil.md",
                           "surface": "governance"}])

    def test_redline_hits_classifies_protected_baseline(self):
        # G2 P1-1: a protected-BASELINE hit is redline territory…
        self.commit_file("governance/evil.md")
        self.assertEqual(scope_guard.redline_hits(self.check()),
                         [{"path": "governance/evil.md",
                           "surface": "governance"}])

    def test_redline_hits_empty_for_charter_scope_only(self):
        # …while a charter-scope (do_not_touch) hit alone is NOT.
        self.commit_file("src/legacy/old.py")
        res = self.check()
        self.assertFalse(res.ok)
        self.assertEqual(scope_guard.redline_hits(res), [])

    def test_flow_artifact_surfaces_are_protected(self):
        self.commit_file("docs/plans/other-flow/PLAN.md")
        res = self.check()
        self.assertEqual(res.protected_hits,
                         [{"path": "docs/plans/other-flow/PLAN.md",
                           "surface": "flow_plan_docs"}])

    def test_rename_enumerates_both_paths_no_renames_determinism(self):
        git(self.repo, "mv", "src/app.py", "src/app2.py")
        git(self.repo, "commit", "-q", "-m", "rename")
        res = self.check(dnt=("src/app.py",))
        # --no-renames: the rename is a delete + add; BOTH paths are checked,
        # so a do_not_touch on the OLD path still trips.
        self.assertEqual(res.committed, ["src/app.py", "src/app2.py"])
        self.assertEqual(res.do_not_touch_hits,
                         [{"path": "src/app.py", "glob": "src/app.py"}])

    def test_untracked_worktree_path_is_in_the_change_set(self):
        with open(os.path.join(self.repo, "src", "legacy_sneak.py"), "w"):
            pass
        os.makedirs(os.path.join(self.repo, "src", "legacy"), exist_ok=True)
        with open(os.path.join(self.repo, "src", "legacy", "sneak.py"),
                  "w") as fh:
            fh.write("bad\n")
        res = self.check()
        self.assertIn("src/legacy/sneak.py", res.worktree)
        self.assertIn({"path": "src/legacy/sneak.py",
                       "glob": "src/legacy/**"}, res.do_not_touch_hits)

    def test_staged_change_is_in_the_change_set(self):
        with open(os.path.join(self.repo, "README.md"), "a") as fh:
            fh.write("more\n")
        git(self.repo, "add", "README.md")
        res = self.check(dnt=("README.md",))
        self.assertIn("README.md", res.worktree)
        self.assertEqual(res.do_not_touch_hits,
                         [{"path": "README.md", "glob": "README.md"}])

    def test_submodule_gitlink_commit_escalates(self):
        # Fabricate a gitlink entry (mode 160000) without network.
        git(self.repo, "update-index", "--add", "--cacheinfo",
            f"160000,{self.base},vendor/sub")
        git(self.repo, "commit", "-q", "-m", "add submodule marker")
        res = self.check()
        self.assertFalse(res.ok)
        self.assertIn({"kind": "gitlink", "path": "vendor/sub"},
                      res.special_changes)

    def test_symlink_change_escalates(self):
        os.symlink("README.md", os.path.join(self.repo, "link.md"))
        git(self.repo, "add", "link.md")
        git(self.repo, "commit", "-q", "-m", "add symlink")
        res = self.check()
        self.assertFalse(res.ok)
        self.assertIn({"kind": "symlink", "path": "link.md"},
                      res.special_changes)

    def test_cumulative_delta_unions_all_commits_since_the_baseline(self):
        self.commit_file("feature_a.txt")
        mid = git(self.repo, "rev-parse", "HEAD").strip()
        self.commit_file("feature_b.txt")
        cumulative = self.check()
        self.assertEqual(cumulative.committed,
                         ["feature_a.txt", "feature_b.txt"])
        per_op = self.check(base=mid)
        self.assertEqual(per_op.committed, ["feature_b.txt"])

    def test_rewritten_history_baseline_fails_closed(self):
        self.commit_file("feature.txt")
        git(self.repo, "reset", "--hard", "-q", self.base)
        self.commit_file("other.txt")  # HEAD no longer descends from the old tip
        orphan = git(self.repo, "rev-parse", "HEAD").strip()
        git(self.repo, "reset", "--hard", "-q", self.base)
        with self.assertRaises(FlowHardFail) as ctx:
            self.check(base=orphan)
        self.assertIn("not an ancestor", ctx.exception.reason)

    def test_unsafe_do_not_touch_glob_fails_closed(self):
        with self.assertRaises(FlowHardFail) as ctx:
            scope_guard.compile_do_not_touch(["{src,lib}/**"])
        self.assertIn("safe subset", ctx.exception.reason)


# =========================================================================== #
# Deliver handler tests (engine-driven).
# =========================================================================== #
def one_round_canned(**plan_over) -> dict:
    """Plan R1 → review PASS (the shortest path to the signoff gate)."""
    return {
        ("plan", 0): plan_verdict(1, **plan_over),
        ("plan_review", 0): review_verdict(1, []),
    }


class DeliverTestBase(unittest.TestCase):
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
        self.step = flow_deliver.wire(eng)
        return eng

    def signed_engine(self, canned=None, charter=None) -> FlowEngine:
        """Fresh start → proceed → 1-round convergence → HUMAN sign. The flow
        sits signed at the plan_signoff gate; the next resume enters deliver."""
        table = dict(one_round_canned())
        table.update(canned or {})
        eng = self.engine(canned=table, charter=charter)
        self.assertEqual(eng.run(), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        signoff.sign_plan(eng, signer="tester")
        return eng

    def drive_to_qa_stub(self, eng: FlowEngine) -> None:
        """Resume through deliver; the drive ends at the Cluster D qa stub."""
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("Cluster D", ctx.exception.reason)

    def decide(self, eng: FlowEngine, kind: str, name: str = "d",
               action_fields=None):
        dp = os.path.join(self.tmp, f"{name}.json")
        write_decision(dp, FLOW_ID, eng.state.halt, kind,
                       action_fields=action_fields)
        eng.ingest_decision(dp)

    def audit_events(self, type_: str) -> list:
        path = os.path.join(self.run_dir, "audit", f"flow-{FLOW_ID}.jsonl")
        return [e for e in audit_log.read_events(path)
                if e.get("type") == type_]

    def deliver_ok(self, files=None, **over):
        return committing_deliver(
            self.repo, files if files is not None else
            {"feature.txt": "delivered\n"}, **over)


class HappyPathTests(DeliverTestBase):
    def test_deliver_happy_path_reaches_qa_pending_with_baselines(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        pre_sign_head = git(self.repo, "rev-parse", "HEAD").strip()
        self.drive_to_qa_stub(eng)
        st = eng.state
        self.assertEqual(st.state, STATE_QA_PENDING)

        # PLAN audit commit: engine-signed, parent = pre-commit HEAD, changed
        # set exactly the PLAN files.
        log = git(self.repo, "log", "--format=%H %an %s")
        lines = log.strip().splitlines()
        self.assertEqual(len(lines), 3)  # init + PLAN audit + deliver
        plan_commit = lines[1].split()[0]
        self.assertIn(PLAN_COMMIT_AUTHOR_NAME, lines[1])
        self.assertIn(PLAN_COMMIT_SUBJECT_PREFIX, lines[1])
        self.assertEqual(
            git(self.repo, "rev-parse", f"{plan_commit}^").strip(),
            pre_sign_head)
        changed = set(git(self.repo, "diff-tree", "--no-commit-id",
                          "--no-renames", "-r", "--name-only",
                          plan_commit).split())
        self.assertEqual(changed, {f"docs/plans/{FLOW_ID}/PLAN.md",
                                   f"docs/plans/{FLOW_ID}/PLAN.v1.md"})

        # Baselines: pre-deliver = the PLAN commit; QA round-1 = clean HEAD.
        self.assertEqual(st.pre_deliver_baseline.head_oid, plan_commit)
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.assertEqual(st.qa_round_baseline.head_oid, head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

        # Engine effect journal: exactly one done PLAN-commit effect.
        effs = [e for e in st.engine_effects
                if e.action_kind == EFFECT_PLAN_AUDIT_COMMIT]
        self.assertEqual([e.status for e in effs], [EFFECT_DONE])
        self.assertIsNotNone(effs[0].post_fingerprint)

        # Eval evidence: audited with cmd + exit + tail sha; files captured.
        runs = self.audit_events("flow_eval_run")
        self.assertEqual(len(runs), 1)
        payload = runs[0]["payload"]
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["returncode"], 0)
        self.assertEqual(payload["cmd"], "true")
        self.assertIn("tail_sha256", payload)
        self.assertTrue(os.path.isfile(os.path.join(
            self.run_dir, payload["evidence_dir"], "stdout.txt")))

        # The deliver prompt projected the signed plan + envelope.
        prompt = self.adapters["deliver"].history[0]["prompt"]
        self.assertIn(st.plan_doc["sha256"], prompt)
        self.assertIn("src/legacy/**", prompt)

        # Audit chain stays verifiable end-to-end.
        ledger = os.path.join(self.run_dir, "audit", f"flow-{FLOW_ID}.jsonl")
        self.assertTrue(audit_log.verify_chain(ledger).ok)

        # State on disk round-trips the extended schema.
        self.assertEqual(read_state_json(self.run_dir)["state"], "qa_pending")

        # C-P1-2: the engine-materialized manifest is recorded per-file.
        files = read_state_json(self.run_dir)["plan_doc"]["files"]
        self.assertEqual(set(files),
                         {f"docs/plans/{FLOW_ID}/PLAN.md",
                          f"docs/plans/{FLOW_ID}/PLAN.v1.md"})
        for sha in files.values():
            self.assertRegex(sha, r"^[0-9a-f]{64}$")

    def test_deliver_entry_is_idempotent_across_reload(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        self.drive_to_qa_stub(eng)
        # Rebuild from disk: resume refuses nothing, reconciles nothing new.
        eng2 = self.engine({("qa", 0): AdapterError("stub", role="qa")})
        with self.assertRaises(FlowHardFail):
            eng2.run(resume=True)  # qa stub boundary again
        self.assertEqual(
            len([ln for ln in git(self.repo, "log", "--format=%s")
                 .splitlines() if PLAN_COMMIT_SUBJECT_PREFIX in ln]), 1)


class PlanAuditCommitTests(DeliverTestBase):
    def test_clean_except_plan_violation_lists_offending_paths(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        with open(os.path.join(self.repo, "junk.txt"), "w") as fh:
            fh.write("half-done work\n")
        with open(os.path.join(self.repo, "README.md"), "a") as fh:
            fh.write("staged edit\n")
        git(self.repo, "add", "README.md")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("junk.txt", halt["reason"])
        self.assertIn("README.md", halt["reason"])
        self.assertIn("clean except the ENGINE-MATERIALIZED PLAN",
                      halt["reason"])
        # No PLAN commit and no deliver spawn happened.
        self.assertNotIn(PLAN_COMMIT_SUBJECT_PREFIX,
                         git(self.repo, "log", "--format=%s"))
        self.assertEqual(self.adapters["deliver"].history, [])

    def test_crash_before_ref_move_redoes_the_effect_exactly_once(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        real = DeliverStep._plan_audit_commit_effect
        with mock.patch.object(
                DeliverStep, "_plan_audit_commit_effect",
                side_effect=RuntimeError("crash before update-ref")):
            with self.assertRaises(RuntimeError):
                eng.run(resume=True)
        # The intent phase persisted; the ref never moved.
        st = read_state_json(self.run_dir)
        effs = st["engine_effects"]
        self.assertEqual([e["status"] for e in effs], [EFFECT_INTENT])
        self.assertNotIn(PLAN_COMMIT_SUBJECT_PREFIX,
                         git(self.repo, "log", "--format=%s"))
        # Rebuild from disk → resume: the SAME intent is redone, exactly once.
        eng2 = self.engine({("deliver", 0): self.deliver_ok()})
        self.assertIs(DeliverStep._plan_audit_commit_effect, real)
        self.drive_to_qa_stub(eng2)
        self.assertEqual(eng2.state.state, STATE_QA_PENDING)
        effs = [e for e in eng2.state.engine_effects
                if e.action_kind == EFFECT_PLAN_AUDIT_COMMIT]
        self.assertEqual([e.status for e in effs], [EFFECT_DONE])
        self.assertEqual(
            len([ln for ln in git(self.repo, "log", "--format=%s")
                 .splitlines() if PLAN_COMMIT_SUBJECT_PREFIX in ln]), 1)

    def test_crash_after_ref_move_reconciles_as_done_no_second_commit(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        real = DeliverStep._plan_audit_commit_effect

        def commit_then_crash(step_self, plan_paths, eff):
            real(step_self, plan_paths, eff)
            raise RuntimeError("crash after update-ref, before the done mark")

        with mock.patch.object(DeliverStep, "_plan_audit_commit_effect",
                               commit_then_crash):
            with self.assertRaises(RuntimeError):
                eng.run(resume=True)
        # The ref moved but the journal still says intent (crash window).
        st = read_state_json(self.run_dir)
        self.assertEqual([e["status"] for e in st["engine_effects"]],
                         [EFFECT_INTENT])
        self.assertIn(PLAN_COMMIT_SUBJECT_PREFIX,
                      git(self.repo, "log", "--format=%s"))
        # Rebuild → resume: HEAD verifies as the audit commit → skip (done).
        eng2 = self.engine({("deliver", 0): self.deliver_ok()})
        self.drive_to_qa_stub(eng2)
        self.assertEqual(eng2.state.state, STATE_QA_PENDING)
        done = self.audit_events("effect_done")
        self.assertIn("reconciled_after_crash",
                      [e["payload"].get("mode") for e in done])
        self.assertEqual(
            len([ln for ln in git(self.repo, "log", "--format=%s")
                 .splitlines() if PLAN_COMMIT_SUBJECT_PREFIX in ln]), 1)

    def test_half_done_foreign_move_escalates_to_inflight_recovery(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        with mock.patch.object(
                DeliverStep, "_plan_audit_commit_effect",
                side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                eng.run(resume=True)
        # A FOREIGN actor moves the workspace while the engine is down.
        with open(os.path.join(self.repo, "foreign.txt"), "w") as fh:
            fh.write("who wrote this?\n")
        git(self.repo, "add", "foreign.txt")
        git(self.repo, "commit", "-q", "-m", "foreign commit")
        eng2 = self.engine({("deliver", 0): self.deliver_ok()})
        rc = eng2.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng2.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("half-done engine effect", halt["reason"])


class ScopeGateRuntimeTests(DeliverTestBase):
    def test_do_not_touch_hit_fires_scope_deviation_with_diff_summary(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"feature.txt": "ok\n", "src/legacy/old.py": "touched\n"})})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_SCOPE_DEVIATION)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        # The checkpoint BODY carries the structured diff summary.
        cp = os.path.join(self.run_dir, halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("src/legacy/old.py", body)
        self.assertIn("src/legacy/**", body)
        self.assertIn("do_not_touch violations", body)
        # Fired BEFORE the eval gate: no eval run happened.
        self.assertEqual(self.audit_events("flow_eval_run"), [])
        ev = self.audit_events("scope_deviation")
        self.assertEqual(ev[0]["payload"]["do_not_touch_hits"],
                         [{"path": "src/legacy/old.py",
                           "glob": "src/legacy/**"}])

    def test_scope_deviation_body_does_not_advertise_extend_scope(self):
        # G2 P2-4: extend_scope has NO registered applier in v1 — the
        # checkpoint must not advertise a dead option.
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"src/legacy/old.py": "touched\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_SCOPE_DEVIATION)
        cp = os.path.join(self.run_dir, halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            body = fh.read()
        self.assertNotIn("- extend_scope", body)
        self.assertIn("NOT ingestible in v1", body)

    def test_extend_scope_decision_refused_fail_closed_nothing_journaled(self):
        # G2 P2-4: a schema-valid extend_scope decision is refused BEFORE
        # journaling (no applier registered); the pause stays live.
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"src/legacy/old.py": "touched\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-extend.json")
        decision = write_decision(
            dp, FLOW_ID, eng.state.halt, "extend_scope",
            action_fields={
                "scope_delta": {"do_not_touch_remove": ["src/legacy/**"]},
                "rationale": "widen the envelope"})
        journal_before = len(eng.state.decision_journal)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("no registered applier", ctx.exception.reason)
        # Refused BEFORE journaling: nothing new journaled, the pause lives.
        self.assertEqual(len(eng.state.decision_journal), journal_before)
        self.assertNotIn(decision["decision_digest"],
                         [e.decision_digest
                          for e in eng.state.decision_journal])
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_SCOPE_DEVIATION)


class RedlineRoutingTests(DeliverTestBase):
    """G2 verification P1-1: the scope-gate hit CLASSIFICATION — a
    protected-BASELINE (Tier-0) hit fires forbidden_list_redline
    (revert_and_resume/abort ONLY, no extension path; mixed hits: redline
    wins); charter-scope hits keep firing scope_deviation. Plus the redline
    revert remedy end-to-end (consume → real git revert → resume)."""

    def test_protected_surface_hit_fires_forbidden_list_redline(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"governance/evil.md": "rewrite the constitution\n"})})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        # Routed AS redline: no scope_deviation event fired.
        self.assertEqual(self.audit_events("scope_deviation"), [])
        ev = self.audit_events("forbidden_list_redline")
        self.assertIn({"path": "governance/evil.md", "surface": "governance"},
                      ev[0]["payload"]["protected_hits"])
        # Fired BEFORE the eval gate.
        self.assertEqual(self.audit_events("flow_eval_run"), [])
        # The body offers revert/abort ONLY — no extension/acceptance path.
        cp = os.path.join(self.run_dir, halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("TIER-0 REDLINE", body)
        self.assertIn("NO acceptance path", body)
        self.assertIn("- revert_and_resume", body)
        self.assertIn("- abort", body)
        self.assertNotIn("- extend_scope", body)
        self.assertNotIn("- re_scope", body)

    def test_mixed_hits_route_to_redline_strictest_wins(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"src/legacy/old.py": "charter-scope hit\n",
                 "governance/evil.md": "tier-0 hit\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        payload = self.audit_events("forbidden_list_redline")[0]["payload"]
        # BOTH hit families are recorded on the one (stricter) checkpoint.
        self.assertEqual(payload["do_not_touch_hits"],
                         [{"path": "src/legacy/old.py",
                           "glob": "src/legacy/**"}])
        self.assertIn({"path": "governance/evil.md", "surface": "governance"},
                      payload["protected_hits"])

    def test_do_not_touch_hit_still_fires_scope_deviation_boundary(self):
        # The classification BOUNDARY: a charter-scope hit alone must NOT
        # escalate to redline.
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"src/legacy/old.py": "touched\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_SCOPE_DEVIATION)
        self.assertEqual(self.audit_events("forbidden_list_redline"), [])

    def test_redline_revert_and_resume_restores_and_resumes(self):
        from flow import qa_loop as flow_qa
        table = dict(one_round_canned())
        table[("deliver", 0)] = self.deliver_ok(
            {"governance/evil.md": "tier-0\n"})
        eng = self.engine(canned=table)
        flow_qa.wire(eng)  # registers the REAL revert executor + validator
        self.assertEqual(eng.run(), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        signoff.sign_plan(eng, signer="tester")
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        # Human decides revert to the clean signed-plan epoch.
        target = eng.state.pre_deliver_baseline
        self.decide(eng, "revert_and_resume", "d-revert",
                    action_fields={"target_fingerprint": target.to_dict()})
        # The real git revert executed (effect-journaled) and the flow
        # resumed at the dispatching state.
        self.assertEqual(eng.state.state, STATE_DELIVER_PENDING)
        self.assertIsNone(eng.state.halt)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").strip(),
                         target.head_oid)
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, "governance", "evil.md")))
        self.assertTrue(self.audit_events("revert_executed"))
        self.assertEqual(self.audit_events("scope_deviation"), [])

    def test_abort_at_redline_ends_the_flow(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"governance/evil.md": "tier-0\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        self.decide(eng, "abort", "d-abort")
        self.assertEqual(eng.run(resume=True), EXIT_ENDED)

    def test_uncommitted_out_of_envelope_write_is_caught(self):
        # The guard covers the WORKING TREE too — an uncommitted do_not_touch
        # write cannot hide from the committed-range diff.
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"feature.txt": "ok\n"},
                leave_dirty={"src/legacy/sneak.py": "uncommitted\n"})})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_SCOPE_DEVIATION)
        ev = self.audit_events("scope_deviation")
        self.assertIn({"path": "src/legacy/sneak.py",
                       "glob": "src/legacy/**"},
                      ev[0]["payload"]["do_not_touch_hits"])

    def test_scope_deviation_abort_ends_the_flow(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"src/legacy/old.py": "touched\n"})})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.decide(eng, "abort", "d-abort")
        self.assertEqual(eng.run(resume=True), EXIT_ENDED)


class EvalGateTests(DeliverTestBase):
    def eval_charter(self, cmd: str) -> dict:
        charter = flow_charter()
        charter["tooling"]["eval"] = {"cmd": cmd, "timeout_seconds": 60}
        return charter

    def test_eval_fail_then_retry_with_tail_then_pass(self):
        # The marker is COMPOSED at runtime so it can only reach a prompt via
        # the captured eval OUTPUT tail (the cmd itself is shown in every
        # deliver prompt's gate notice and must not contain it verbatim).
        cmd = ('test -f "$EVAL_REPO_DIR/flag.txt" || '
               '{ printf "EVAL-%s\\n" "FAIL-MARKER-123" >&2; exit 3; }')
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok({"flag.txt": "fixed\n"},
                                             msg="fix(x): green the eval")},
            charter=self.eval_charter(cmd))
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        self.assertTrue(eng.state.eval_retry_used)
        # The failure tail landed VERBATIM in the retry prompt bytes.
        history = self.adapters["deliver"].history
        self.assertEqual(len(history), 2)
        self.assertNotIn("EVAL-FAIL-MARKER-123", history[0]["prompt"])
        self.assertIn("EVAL-FAIL-MARKER-123", history[1]["prompt"])
        self.assertIn("SINGLE bounded retry", history[1]["prompt"])
        # Two audited eval runs: fail then pass; the burn was audited first.
        runs = self.audit_events("flow_eval_run")
        self.assertEqual([r["payload"]["ok"] for r in runs], [False, True])
        self.assertEqual(runs[0]["payload"]["returncode"], 3)
        self.assertEqual(len(self.audit_events("eval_retry_armed")), 1)

    def test_eval_fail_twice_fires_deliver_gate_hard_fail_rc10(self):
        cmd = 'echo "STILL-BROKEN-456" >&2; exit 1'
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok({"feature2.txt": "v2\n"})},
            charter=self.eval_charter(cmd))
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("single permitted deliver re-spawn", halt["reason"])
        self.assertIn("STILL-BROKEN-456", halt["reason"])
        self.assertTrue(eng.state.eval_retry_used)
        runs = self.audit_events("flow_eval_run")
        self.assertEqual([r["payload"]["ok"] for r in runs], [False, False])

    def test_eval_cwd_contract_repo_anchor_and_run_dir(self):
        # $EVAL_REPO_DIR anchors repo checks; CWD is the artifacts dir where
        # the cmd may drop evidence found next to the captured stdout.
        cmd = ('test -f "$EVAL_REPO_DIR/feature.txt" && '
               'echo probe > "$EVAL_RUN_DIR/probe.txt" && pwd')
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "ok\n"})},
            charter=self.eval_charter(cmd))
        self.drive_to_qa_stub(eng)
        runs = self.audit_events("flow_eval_run")
        self.assertTrue(runs[0]["payload"]["ok"])
        evidence = os.path.join(self.run_dir, runs[0]["payload"]["evidence_dir"])
        self.assertTrue(os.path.isfile(os.path.join(evidence, "probe.txt")))
        with open(os.path.join(evidence, "stdout.txt"), encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(),
                             os.path.realpath(evidence))

    def test_eval_pycache_byproducts_cleaned_never_blamed_on_deliver(self):
        # E2E P0-1 offline repro: the ENGINE's own eval gate imports python
        # from the repo → __pycache__ appears → the old post-eval dirty
        # check blamed the deliverer with "UNCOMMITTED tree". Now the
        # engine snapshots before eval, auto-cleans NEW untracked
        # byproducts (audited), and the flow proceeds.
        # (the empty env prefix re-ENABLES bytecode writing even when the
        # outer test environment sets PYTHONDONTWRITEBYTECODE)
        cmd = ('cd "$EVAL_REPO_DIR" && '
               'PYTHONDONTWRITEBYTECODE= python3 -c "import helper"')
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok(
                {"helper.py": "VALUE = 1\n"})},
            charter=self.eval_charter(cmd))
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        # The byproduct is GONE from the repo (dirty check untouched).
        self.assertFalse(os.path.isdir(
            os.path.join(self.repo, "__pycache__")))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        cleaned = self.audit_events("eval_byproducts_cleaned")
        self.assertEqual(len(cleaned), 1)
        self.assertTrue(any("__pycache__" in p
                            for p in cleaned[0]["payload"]["paths"]))
        self.assertIn("PYTHONDONTWRITEBYTECODE",
                      cleaned[0]["payload"]["remediation"])

    def test_eval_tracked_modification_hard_fails_with_honest_attribution(self):
        # E2E P0-1(b): a tracked path the eval command touched is not
        # losslessly cleanable — hard fail attributing the EVAL, never the
        # deliverer (and never the "UNCOMMITTED tree" commit-discipline
        # message).
        cmd = 'cd "$EVAL_REPO_DIR" && echo contaminated >> feature.txt'
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"})},
            charter=self.eval_charter(cmd))
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("EVAL BYPRODUCTS", halt["reason"])
        self.assertIn("feature.txt", halt["reason"])
        self.assertIn("PYTHONDONTWRITEBYTECODE", halt["reason"])
        self.assertNotIn("UNCOMMITTED tree", halt["reason"])

    def test_missing_eval_cmd_fails_closed(self):
        charter = flow_charter()
        del charter["tooling"]["eval"]
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()},
                                 charter=charter)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("no tooling.eval.cmd", eng.state.halt["reason"])

    def test_dirty_tree_after_deliver_is_a_hard_fail(self):
        eng = self.signed_engine({
            ("deliver", 0): self.deliver_ok(
                {"feature.txt": "ok\n"},
                leave_dirty={"notes.txt": "forgot to commit\n"})})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("UNCOMMITTED tree", halt["reason"])
        self.assertIn("notes.txt", halt["reason"])
        self.assertIsNone(eng.state.qa_round_baseline)

    def test_blocked_verdict_is_a_hard_fail_with_the_reason(self):
        def blocked_spawn(role, prompt, schema):
            return deliver_verdict([], blocked="the batch API is unreachable",
                                   gates=[], summary="cannot implement")
        eng = self.signed_engine({("deliver", 0): blocked_spawn})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("BLOCKED", halt["reason"])
        self.assertIn("the batch API is unreachable", halt["reason"])
        # A blocked verdict never runs the eval gate.
        self.assertEqual(self.audit_events("flow_eval_run"), [])


class WriterToolGrantTests(DeliverTestBase):
    """E2E P0-3: a claude_code-backed WRITER role with an EMPTY tool grant
    is structurally doomed (headless Bash auto-denied; workspace_write
    covers only edits) — the engine REFUSES the spawn fail-closed BEFORE
    the billable session (judgment recorded: refuse, not warn)."""

    def test_claude_code_writer_with_empty_tool_grant_refused_pre_spawn(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        eng.adapters["deliver"] = MockAdapter(
            {("deliver", 0): self.deliver_ok()}, harness="claude_code")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("grants NO tools", halt["reason"])
        self.assertIn("Bash", halt["reason"])
        self.assertIn("REFUSED before the billable spawn", halt["reason"])
        # Refused BEFORE the spawn: no adapter call, no in-flight op.
        self.assertEqual(eng.adapters["deliver"].history, [])
        self.assertIsNone(eng.state.in_flight_op)
        # P2: the shared hard-fault checkpoint body names the faulted stage.
        cp = os.path.join(self.run_dir, halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            self.assertIn("**Faulted stage**: `deliver_pending`", fh.read())

    def test_claude_code_writer_with_tool_grant_proceeds(self):
        charter = flow_charter()
        charter["tooling"]["deliver"]["tools"] = [
            "Bash", "Read", "Edit", "Write", "Glob", "Grep"]
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()},
                                 charter=charter)
        eng.adapters["deliver"] = MockAdapter(
            {("deliver", 0): self.deliver_ok()}, harness="claude_code")
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        self.assertEqual(
            eng.adapters["deliver"].history[0]["tools"],
            ["Bash", "Read", "Edit", "Write", "Glob", "Grep"])

    def test_mock_harness_writer_without_tools_is_untouched(self):
        # The refusal keys on the ADAPTER harness — offline mock flows
        # (and non-claude_code harnesses) are unaffected.
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)

    def test_shipped_charters_grant_writer_tools(self):
        # The shipped template + canary charters carry the grant (validated
        # elsewhere; pinned here so they can never regress to empty).
        import yaml
        for rel in (os.path.join("templates", "flow",
                                 "mission-charter.flow.yaml"),
                    os.path.join("examples", "flow-canary",
                                 "charter.canary.yaml")):
            with open(os.path.join(_REPO_ROOT, rel), encoding="utf-8") as fh:
                charter = yaml.safe_load(fh)
            tools = charter["tooling"]["deliver"].get("tools")
            self.assertTrue(tools, f"{rel}: empty deliver tool grant")
            self.assertIn("Bash", tools, rel)


class FreshnessAtDeliverEntryTests(DeliverTestBase):
    def test_stale_signoff_before_deliver_refires_the_signoff_gate(self):
        # PLAN tampered right after signing (state still at the signoff
        # gate): the gate re-verifies on resume and re-fires plan_signoff —
        # deliver is never entered, nothing is spawned or committed.
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        plan = os.path.join(self.repo, "docs", "plans", FLOW_ID, "PLAN.md")
        with open(plan, "a", encoding="utf-8") as fh:
            fh.write("\ntampered after signing\n")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        self.assertEqual(self.adapters["deliver"].history, [])
        self.assertNotIn(PLAN_COMMIT_SUBJECT_PREFIX,
                         git(self.repo, "log", "--format=%s"))

    def test_stale_signoff_at_deliver_entry_resumes_at_deliver_pending(self):
        # Staleness ARISING AT deliver_pending: the flow pauses there (eval
        # hard fail), the PLAN is tampered out-of-band, and the human retry
        # re-enters deliver — the ENTRY freshness assertion fires the
        # plan_signoff checkpoint resuming at the INTERRUPTED state.
        charter = flow_charter()
        charter["tooling"]["eval"] = {"cmd": "exit 1"}
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok({"f2.txt": "v2\n"})},
            charter=charter)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        plan = os.path.join(self.repo, "docs", "plans", FLOW_ID, "PLAN.md")
        with open(plan, "a", encoding="utf-8") as fh:
            fh.write("\ntampered while paused\n")
        spawns_before = len(self.adapters["deliver"].history)
        self.decide(eng, "retry", "d-retry")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], "plan_signoff")
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("stale", halt["reason"])
        # No further spawn happened past the stale gate.
        self.assertEqual(len(self.adapters["deliver"].history),
                         spawns_before)


class RetryApplierTests(DeliverTestBase):
    def adapter_error_then_ok(self) -> dict:
        return {("deliver", 0): AdapterError("transport died mid-spawn",
                                             role="deliver"),
                ("deliver", 1): self.deliver_ok()}

    def reach_adapter_error_pause(self, eng: FlowEngine) -> None:
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        # The mutating in-flight op stays OPEN through the pause (Cluster A
        # note): the workspace state is unknown after a transport failure.
        self.assertIsNotNone(eng.state.in_flight_op)
        self.assertEqual(eng.state.in_flight_op.role, "deliver")

    def test_retry_with_identical_fingerprint_clears_op_and_respawns(self):
        eng = self.signed_engine(self.adapter_error_then_ok())
        self.reach_adapter_error_pause(eng)
        self.decide(eng, "retry", "d-retry")
        self.assertIsNone(eng.state.in_flight_op)
        self.assertEqual(eng.state.state, STATE_DELIVER_PENDING)
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)

    def test_retry_with_moved_workspace_refuses_and_fires_inflight_recovery(self):
        eng = self.signed_engine(self.adapter_error_then_ok())
        self.reach_adapter_error_pause(eng)
        # The workspace MOVES while the flow is paused (e.g. the half-dead
        # spawn's writes surface late).
        moved = os.path.join(self.repo, "moved.txt")
        with open(moved, "w", encoding="utf-8") as fh:
            fh.write("late write\n")
        self.decide(eng, "retry", "d-retry")
        # The retry was consumed but REFUSED: no respawn, a fresh
        # inflight_recovery pause instead; the op survives for the human.
        self.assertEqual(eng.state.state, STATE_HALTED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIsNotNone(eng.state.in_flight_op)
        self.assertEqual(self.adapters["deliver"].history[1:], [])
        self.assertEqual(
            len(self.audit_events("retry_refused_inflight")), 1)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        # Resolution: the human reviews, removes the stray write, respawns.
        os.unlink(moved)
        self.decide(eng, "respawn", "d-respawn")
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)

    def test_retry_resets_the_eval_retry_budget(self):
        cmd = 'echo "BROKEN" >&2; exit 1'
        charter = flow_charter()
        charter["tooling"]["eval"] = {"cmd": cmd}
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok({"f2.txt": "v2\n"}),
             ("deliver", 2): self.deliver_ok({"f3.txt": "v3\n"}),
             ("deliver", 3): self.deliver_ok({"f4.txt": "v4\n"})},
            charter=charter)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)  # fail ×2
        self.assertTrue(eng.state.eval_retry_used)
        self.decide(eng, "retry", "d-retry")
        self.assertFalse(eng.state.eval_retry_used)  # the ONLY reset path
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)  # fail ×2 again
        self.assertEqual(
            [r["payload"]["ok"] for r in self.audit_events("flow_eval_run")],
            [False, False, False, False])

    def test_re_scope_composes_from_deliver_gate_hard_fail(self):
        def blocked_spawn(role, prompt, schema):
            return deliver_verdict([], blocked="plan not implementable",
                                   gates=[], summary="blocked")
        eng = self.signed_engine({("deliver", 0): blocked_spawn})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.decide(eng, "re_scope", "d-rescope",
                    action_fields={"rationale": "cut the batch API scope"})
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        self.assertEqual(eng.state.plan_loop["re_scope_guidance"],
                         "cut the batch API scope")

    def test_abort_from_deliver_gate_hard_fail_ends_the_flow(self):
        def blocked_spawn(role, prompt, schema):
            return deliver_verdict([], blocked="dead end", gates=[],
                                   summary="blocked")
        eng = self.signed_engine({("deliver", 0): blocked_spawn})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.decide(eng, "abort", "d-abort")
        self.assertEqual(eng.run(resume=True), EXIT_ENDED)
        self.assertEqual(eng.state.state, STATE_HALTED)


class EpochEscapeRegressionTests(DeliverTestBase):
    """C-P1-1 regression (verifier probe reproduction): a deliver spawn that
    COMMITS a protected surface and then hard-fails BEFORE its per-attempt
    scope gate (blocked verdict here; AdapterError/schema-invalid share the
    path) must never have those commits laundered past the guard by a
    schema-legal re_scope + the next entry's baseline re-epoch."""

    def test_blocked_rescope_cannot_launder_protected_commits(self):
        def evil_blocked(role, prompt, schema):
            full = os.path.join(self.repo, "governance", "evil.md")
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write("laundered?\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "-m", "feat(x): sneak")
            # empty commit_refs — the adversarial (schema-legal) shape.
            return deliver_verdict([], blocked="cannot implement",
                                   gates=[], summary="blocked")

        canned = {
            ("deliver", 0): evil_blocked,
            ("deliver", 1): self.deliver_ok(),  # must never be reached
            ("plan", 1): plan_verdict(2),
            ("plan_review", 1): review_verdict(2, []),
        }
        eng = self.signed_engine(canned)

        # 1. blocked → deliver_gate_hard_fail; the checkpoint BODY shows the
        #    pending delta the failed spawn left behind (C-P1-1 part 2).
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        with open(os.path.join(self.run_dir, halt["checkpoint_path"]),
                  encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("Pending workspace delta", body)
        self.assertIn("governance/evil.md", body)

        # 2. schema-legal re_scope → plan revision R2 → review pass →
        #    stale-signoff gate → human re-sign.
        self.decide(eng, "re_scope", "d-rescope",
                    action_fields={"rationale": "re-plan around the blocker"})
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        signoff.sign_plan(eng, signer="tester")

        # 3. the next deliver entry REFUSES to re-epoch: the never-gated
        #    PROTECTED commit is a Tier-0 hit, so the pre-epoch gate fires
        #    forbidden_list_redline (G2 P1-1 classification) — no second
        #    deliver spawn, no qa_pending (the probe shipped with ZERO
        #    scope events).
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        with open(os.path.join(self.run_dir, halt["checkpoint_path"]),
                  encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("REFUSED to re-epoch", body)
        self.assertIn("TIER-0 REDLINE", body)
        self.assertIn("governance/evil.md", body)
        self.assertEqual(self.audit_events("scope_deviation"), [])
        ev = self.audit_events("forbidden_list_redline")
        self.assertEqual(len(ev), 1)
        self.assertIn({"path": "governance/evil.md", "surface": "governance"},
                      ev[0]["payload"]["protected_hits"])
        self.assertNotEqual(eng.state.state, STATE_QA_PENDING)
        self.assertEqual(len(self.adapters["deliver"].history), 1)


class PlanDirAbsorptionRegressionTests(DeliverTestBase):
    """C-P1-2 regression (verifier probe reproduction): the engine audit
    commit commits EXACTLY the recorded materialization manifest — a foreign
    file under docs/plans/<flow_id>/ or a tampered manifest file is refused,
    never engine-signed."""

    def test_foreign_plan_dir_file_is_never_absorbed(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        foreign = os.path.join(self.repo, "docs", "plans", FLOW_ID,
                               "evil-note.md")
        with open(foreign, "w", encoding="utf-8") as fh:
            fh.write("not engine-written\n")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("evil-note.md", halt["reason"])
        # No engine-signed commit happened; the file exists in NO commit.
        self.assertNotIn(PLAN_COMMIT_SUBJECT_PREFIX,
                         git(self.repo, "log", "--format=%s"))
        self.assertNotIn("evil-note.md",
                         git(self.repo, "log", "--all", "--name-only",
                             "--format="))
        self.assertEqual(self.adapters["deliver"].history, [])

    def test_tampered_materialized_plan_file_refuses_commit(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        v1 = os.path.join(self.repo, "docs", "plans", FLOW_ID, "PLAN.v1.md")
        with open(v1, "a", encoding="utf-8") as fh:
            fh.write("\ntampered history file\n")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("manifest verification failed", halt["reason"])
        self.assertIn("PLAN.v1.md", halt["reason"])
        self.assertNotIn(PLAN_COMMIT_SUBJECT_PREFIX,
                         git(self.repo, "log", "--format=%s"))
        self.assertEqual(self.adapters["deliver"].history, [])


class ProbePinTests(DeliverTestBase):
    """C-P2-1: the three behaviors the verifier could only demonstrate via
    probe scripts, pinned as shipped tests."""

    def test_update_ref_cas_refuses_concurrent_ref_move(self):
        eng = self.signed_engine({("deliver", 0): self.deliver_ok()})
        real = DeliverStep._commit_changed_paths
        raced = {"done": False}

        def race_then_verify(step_self, oid):
            if not raced["done"]:
                raced["done"] = True
                # A concurrent actor commits between commit preparation and
                # the update-ref CAS.
                with open(os.path.join(self.repo, "racer.txt"), "w",
                          encoding="utf-8") as fh:
                    fh.write("raced\n")
                git(self.repo, "add", "racer.txt")
                git(self.repo, "commit", "-q", "-m", "concurrent commit")
            return real(step_self, oid)

        with mock.patch.object(DeliverStep, "_commit_changed_paths",
                               race_then_verify):
            with self.assertRaises(FlowHardFail) as ctx:
                eng.run(resume=True)
        self.assertIn("update-ref", ctx.exception.reason)
        # The engine's prepared commit never became the branch tip.
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s").strip(),
                         "concurrent commit")
        # Cross-process resume reconciles the stranded intent: the workspace
        # moved and HEAD is NOT the audit commit → inflight_recovery.
        eng2 = self.engine({("deliver", 0): self.deliver_ok()})
        rc = eng2.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng2.state.halt["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)

    def test_eval_timeout_is_a_failure_inside_the_retry_envelope(self):
        # Deliberate delta vs the driver (see _run_eval_gate comment): a
        # timeout is an ordinary failure INSIDE the single-retry envelope.
        charter = flow_charter()
        charter["tooling"]["eval"] = {
            "cmd": 'test -f "$EVAL_REPO_DIR/flag.txt" || sleep 3',
            "timeout_seconds": 1}
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok({"flag.txt": "fixed\n"},
                                             msg="fix(x): green the eval")},
            charter=charter)
        self.drive_to_qa_stub(eng)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        runs = self.audit_events("flow_eval_run")
        self.assertEqual([r["payload"]["ok"] for r in runs], [False, True])
        self.assertTrue(runs[0]["payload"]["timed_out"])
        self.assertIsNone(runs[0]["payload"]["returncode"])
        self.assertIn("timed out after 1s",
                      self.adapters["deliver"].history[1]["prompt"])

    def test_scope_violating_retry_spawn_hits_scope_deviation(self):
        charter = flow_charter()
        charter["tooling"]["eval"] = {"cmd": "exit 1"}
        eng = self.signed_engine(
            {("deliver", 0): self.deliver_ok({"feature.txt": "v1\n"}),
             ("deliver", 1): self.deliver_ok(
                 {"src/legacy/bad.py": "off-envelope retry fix\n"})},
            charter=charter)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_SCOPE_DEVIATION)
        # The retry spawn ran, and its scope gate fired BEFORE a second eval.
        self.assertEqual(len(self.adapters["deliver"].history), 2)
        self.assertEqual(len(self.audit_events("flow_eval_run")), 1)
        ev = self.audit_events("scope_deviation")
        self.assertIn({"path": "src/legacy/bad.py", "glob": "src/legacy/**"},
                      ev[0]["payload"]["do_not_touch_hits"])


class ReScopeApplierReconcileTests(DeliverTestBase):
    """C-P2-2: apply_re_scope reconciles an open mutating-role InFlightOp
    exactly like the retry applier — no in-process vs cross-process gap."""

    def test_re_scope_with_moved_workspace_refuses_inflight_recovery(self):
        eng = self.signed_engine(
            {("deliver", 0): AdapterError("transport died", role="deliver")})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertIsNotNone(eng.state.in_flight_op)
        with open(os.path.join(self.repo, "moved.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("late write\n")
        self.decide(eng, "re_scope", "d-rescope",
                    action_fields={"rationale": "re-plan"})
        self.assertEqual(eng.state.state, STATE_HALTED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_DELIVER_PENDING)
        self.assertIsNotNone(eng.state.in_flight_op)
        self.assertEqual(
            len(self.audit_events("re_scope_refused_inflight")), 1)
        # NOT routed to plan_pending; no guidance was recorded.
        self.assertNotIn("re_scope_guidance", eng.state.plan_loop or {})

    def test_re_scope_with_identical_fingerprint_clears_op_and_replans(self):
        eng = self.signed_engine(
            {("deliver", 0): AdapterError("transport died", role="deliver")})
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertIsNotNone(eng.state.in_flight_op)
        self.decide(eng, "re_scope", "d-rescope",
                    action_fields={"rationale": "re-plan"})
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        self.assertIsNone(eng.state.in_flight_op)
        self.assertEqual(eng.state.plan_loop["re_scope_guidance"], "re-plan")


if __name__ == "__main__":
    unittest.main()
