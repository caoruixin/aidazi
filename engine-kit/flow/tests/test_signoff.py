"""Cluster B tests — flow.signoff: stamp (--sign-plan) → signed, every stale
kind recomputed LIVE (PLAN.md edit / skill-grant change / charter change /
requirement-snapshot tamper — plus ledger-INDEPENDENCE), the ordered delta
chain (binds prev digest, effective digest = chain head, freshness follows the
chain-head authority, an appended delta moves the head), the re-sign-after-
stale path through the plan_signoff checkpoint, the wired freshness hook
firing fail-closed before mutating operations, and the position/review-PASS
sign refusals. Hermetic: MockAdapter, temp git repos, injected clock."""

import json
import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR, os.path.join(_ENGINE_KIT_DIR, "audit")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from adapters import MockAdapter  # noqa: E402
from flow import plan_loop, signoff, skills_select  # noqa: E402
from flow.engine import EXIT_PAUSED, FlowEngine  # noqa: E402
from flow.state import (  # noqa: E402
    STATE_DELIVER_PENDING, STATE_HALTED, STATE_PLAN_SIGNOFF_PENDING,
    STATE_QA_PENDING, FlowHardFail)
from _flow_test_support import (  # noqa: E402
    FakeClock,
    finding,
    flow_charter,
    make_git_repo,
    plan_verdict,
    review_verdict,
    write_decision,
    write_requirement,
)

FLOW_ID = "flow-so-1"


def two_round_canned() -> dict:
    return {
        ("plan", 0): plan_verdict(1, requested=["writing-plans"],
                                  locked=["use sqlite"]),
        ("plan", 1): plan_verdict(2, respond_to=["PR-1"]),
        ("plan_review", 0): review_verdict(1, [finding("PR-1", "P1")]),
        ("plan_review", 1): review_verdict(2, []),
    }


class SignoffTestBase(unittest.TestCase):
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
        adapters = {role: MockAdapter(dict(canned or {}), harness="mock")
                    for role in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(
            charter if charter is not None else self.charter,
            self.repo, adapters=adapters, flow_id=FLOW_ID,
            run_dir=self.run_dir, clock=self.clock,
            requirement_path=self.requirement)
        plan_loop.wire(eng)
        return eng

    def at_signoff_gate(self) -> FlowEngine:
        """Fresh start → proceed → 2-round convergence → plan_signoff rc10."""
        eng = self.engine(two_round_canned())
        self.assertEqual(eng.run(), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        return eng

    def plan_path(self) -> str:
        return os.path.join(self.repo, "docs", "plans", FLOW_ID, "PLAN.md")


class StampTests(SignoffTestBase):
    def test_stamp_then_signed_then_resume_reaches_deliver_stub(self):
        eng = self.at_signoff_gate()
        digest, path = signoff.sign_plan(eng, signer="tester")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["signed_scope_hash"], digest)
        self.assertEqual(doc["deltas"], [])
        self.assertEqual(doc["signer"], "tester")
        # the base binds ALL four inputs, per-role skill hashes included.
        self.assertEqual(
            sorted(doc["base"]), ["charter_hash",
                                  "effective_skill_hash_by_role",
                                  "plan_doc_sha256",
                                  "requirement_snapshot_sha256"])
        self.assertEqual(
            sorted(doc["base"]["effective_skill_hash_by_role"]),
            ["flow_deliver", "flow_plan", "flow_qa"])
        # the accepted writing-plans grant makes deliver ≠ qa hashes.
        hashes = doc["base"]["effective_skill_hash_by_role"]
        self.assertNotEqual(hashes["flow_deliver"], hashes["flow_qa"])
        # stamping closed the pause: the flow re-enters the gate on resume.
        self.assertEqual(eng.state.state, STATE_PLAN_SIGNOFF_PENDING)
        self.assertIsNone(eng.state.halt)
        status, reasons = signoff.plan_signoff_status(eng)
        self.assertEqual((status, reasons), ("signed", []))
        # resume: gate verifies freshness → deliver_pending → Cluster C stub.
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("Cluster C", ctx.exception.reason)
        self.assertEqual(eng.state.state, STATE_DELIVER_PENDING)

    def test_sign_refused_when_not_at_the_gate(self):
        eng = self.engine(two_round_canned())
        self.assertEqual(eng.run(), EXIT_PAUSED)  # mission_start pause
        with self.assertRaises(FlowHardFail) as ctx:
            signoff.sign_plan(eng, signer="tester")
        self.assertIn("plan_signoff gate", ctx.exception.reason)

    def test_sign_refused_when_review_not_passed(self):
        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(1, [finding("PR-1", "P0")]),
        }
        eng = self.engine(canned)
        self.assertEqual(eng.run(), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-p.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        # FAIL round folded; force the position to the gate — the review-PASS
        # refusal (not the position refusal) must catch the unpassed review.
        eng.state.halt = None
        eng.state.state = STATE_PLAN_SIGNOFF_PENDING
        with self.assertRaises(FlowHardFail) as ctx:
            signoff.sign_plan(eng, signer="tester")
        self.assertIn("not PASSed", ctx.exception.reason)

    def test_sign_refused_on_tampered_ledger_derived_count(self):
        # Verification P2-4: sign_plan RECOMPUTES the blocking count from the
        # folded findings — a hand-edited ledger that smuggles an open P0 in
        # while keeping the stored derived_blocking_count at 0 must not sign.
        eng = self.at_signoff_gate()
        ledger_path = os.path.join(self.run_dir, "round-ledger.json")
        with open(ledger_path, encoding="utf-8") as fh:
            doc = json.load(fh)
        last = doc["rounds"][-1]
        last["findings"].append({"id": "SMUGGLED-P0", "severity": "P0",
                                 "status": "open", "first_seen_round": 1})
        self.assertEqual(last["derived_blocking_count"], 0)  # stored field lies
        with open(ledger_path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        with self.assertRaises(FlowHardFail) as ctx:
            signoff.sign_plan(eng, signer="tester")
        self.assertIn("not PASSed", ctx.exception.reason)
        self.assertIn("1 blocking", ctx.exception.reason)

    def test_sign_refused_on_out_of_band_plan_edit(self):
        eng = self.at_signoff_gate()
        with open(self.plan_path(), "a", encoding="utf-8") as fh:
            fh.write("\nsneaky unreviewed line\n")
        with self.assertRaises(FlowHardFail) as ctx:
            signoff.sign_plan(eng, signer="tester")
        self.assertIn("out-of-band edit", ctx.exception.reason)


class StaleKindTests(SignoffTestBase):
    def signed_engine(self) -> FlowEngine:
        eng = self.at_signoff_gate()
        signoff.sign_plan(eng, signer="tester")
        return eng

    def assert_stale(self, eng, needle: str):
        status, reasons = signoff.plan_signoff_status(eng)
        self.assertEqual(status, "stale", reasons)
        self.assertTrue(any(needle in r for r in reasons), reasons)

    def test_plan_md_edit_goes_stale(self):
        eng = self.signed_engine()
        with open(self.plan_path(), "a", encoding="utf-8") as fh:
            fh.write("\npost-sign edit\n")
        self.assert_stale(eng, "PLAN document content")

    def test_skill_grant_change_goes_stale(self):
        eng = self.signed_engine()
        eng.state.skill_grant["accepted"].append("brainstorming")
        self.assert_stale(eng, "per-role effective skill config")

    def test_charter_change_goes_stale(self):
        eng = self.signed_engine()
        changed = flow_charter()
        changed["budget"] = {"max_wall_clock_minutes": 999}
        eng2 = FlowEngine(changed, self.repo, adapters=eng.adapters,
                          flow_id=FLOW_ID, run_dir=self.run_dir,
                          clock=self.clock)
        plan_loop.wire(eng2)
        eng2.state = eng.state  # same flow state, drifted charter
        self.assert_stale(eng2, "charter content")

    def test_requirement_snapshot_tamper_goes_stale(self):
        eng = self.signed_engine()
        with open(os.path.join(self.run_dir, "requirement.snapshot.md"),
                  "a", encoding="utf-8") as fh:
            fh.write("\ntampered\n")
        self.assert_stale(eng, "requirement snapshot content")

    def test_signoff_document_tamper_goes_stale(self):
        eng = self.signed_engine()
        path = signoff.signoff_path(eng)
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["base"]["plan_doc_sha256"] = "f" * 64
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        self.assert_stale(eng, "signed_scope_hash")

    def test_round_ledger_is_independent_of_freshness(self):
        # QA rounds mutate the ledger post-signoff — that must NEVER stale the
        # plan signature (the ledger is not in the signoff basis).
        eng = self.signed_engine()
        ledger_path = os.path.join(self.run_dir, "round-ledger.json")
        with open(ledger_path, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["env_fixtures"] = [{"id": "db", "note": "post-sign env note"}]
        with open(ledger_path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        status, reasons = signoff.plan_signoff_status(eng)
        self.assertEqual((status, reasons), ("signed", []))


class DeltaChainTests(SignoffTestBase):
    def test_delta_binds_prev_and_moves_the_effective_digest(self):
        eng = self.at_signoff_gate()
        base_digest, _ = signoff.sign_plan(eng, signer="tester")
        head1 = signoff.append_delta(
            eng, kind="allowlist_extension",
            content={"write_allowlist": ["e2e/**", "docs/qa-reports/**"]},
            signer="tester")
        doc = signoff.load_signoff(eng)
        self.assertEqual(doc["deltas"][0]["prev_digest"], base_digest)
        self.assertEqual(signoff.effective_digest(doc), head1)
        self.assertNotEqual(head1, base_digest)  # old-head bindings now dead
        head2 = signoff.append_delta(
            eng, kind="scope_amendment", content={"do_not_touch": ["src/**"]},
            signer="tester")
        doc = signoff.load_signoff(eng)
        self.assertEqual(doc["deltas"][1]["prev_digest"], head1)
        self.assertEqual(signoff.effective_digest(doc), head2)
        self.assertIsNone(signoff.verify_chain(doc))
        # a delta whose content is tampered breaks the chain digests.
        doc["deltas"][0]["content"]["write_allowlist"].append("sneaky/**")
        self.assertIsNotNone(signoff.verify_chain(doc))

    def test_freshness_follows_the_chain_head_authority(self):
        # a post-sign grant change is STALE against the base — until a signed
        # skill_grant delta ratifies the new per-role map (delta content IS
        # the freshness basis, R2 P0-4).
        eng = self.at_signoff_gate()
        signoff.sign_plan(eng, signer="tester")
        eng.state.skill_grant["accepted"].append("brainstorming")
        status, _ = signoff.plan_signoff_status(eng)
        self.assertEqual(status, "stale")
        live_map = skills_select.effective_skill_hash_by_role(
            eng.charter, eng.state.skill_grant["accepted"])
        signoff.append_delta(eng, kind="skill_grant",
                             content={"effective_skill_hash_by_role": live_map},
                             signer="tester")
        status, reasons = signoff.plan_signoff_status(eng)
        self.assertEqual((status, reasons), ("signed", []))
        # tampering the ratified delta's map re-breaks the chain.
        doc = signoff.load_signoff(eng)
        doc["deltas"][0]["content"]["effective_skill_hash_by_role"][
            "flow_qa"] = "e" * 64
        with open(signoff.signoff_path(eng), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        status, _ = signoff.plan_signoff_status(eng)
        self.assertEqual(status, "stale")


class FreshnessHookTests(SignoffTestBase):
    def test_wired_hook_fires_plan_signoff_checkpoint_fail_closed(self):
        eng = self.at_signoff_gate()
        signoff.sign_plan(eng, signer="tester")
        # simulate a later mutating-operation site with a stale signature.
        eng.state.state = STATE_QA_PENDING
        eng.state.skill_grant["accepted"].append("brainstorming")
        with self.assertRaises(FlowHardFail) as ctx:
            eng._assert_signoff_fresh()
        self.assertEqual(ctx.exception.checkpoint_id, "plan_signoff")
        self.assertEqual(eng.state.state, STATE_HALTED)
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], "plan_signoff")
        # the pause resumes at the INTERRUPTED state, not at the plan gate.
        self.assertEqual(halt["halt_resume_state"], STATE_QA_PENDING)

    def test_unsigned_post_signoff_operation_fails_closed(self):
        eng = self.at_signoff_gate()
        eng.state.halt = None
        eng.state.state = STATE_QA_PENDING  # no signature on record at all
        with self.assertRaises(FlowHardFail):
            eng._assert_signoff_fresh()
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")

    def test_re_sign_after_stale_through_the_gate(self):
        eng = self.at_signoff_gate()
        first, _ = signoff.sign_plan(eng, signer="tester")
        # a later grant makes the signature stale BEFORE the resume consumes
        # it → the gate re-fires plan_signoff instead of advancing.
        eng.state.skill_grant["accepted"].append("brainstorming")
        eng._save_state()
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        self.assertIn("stale", eng.state.halt["reason"])
        # re-sign over the LIVE inputs (fresh doc, empty chain) → advance.
        second, _ = signoff.sign_plan(eng, signer="tester")
        self.assertNotEqual(first, second)
        status, reasons = signoff.plan_signoff_status(eng)
        self.assertEqual((status, reasons), ("signed", []))
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("Cluster C", ctx.exception.reason)
        self.assertEqual(eng.state.state, STATE_DELIVER_PENDING)


class PureHelperTests(unittest.TestCase):
    def test_signed_scope_hash_is_canonical_and_input_sensitive(self):
        base = {"plan_doc_sha256": "a" * 64,
                "requirement_snapshot_sha256": "b" * 64,
                "charter_hash": "c" * 64,
                "effective_skill_hash_by_role": {"flow_deliver": "d" * 64,
                                                 "flow_qa": "e" * 64}}
        h1 = signoff.compute_signed_scope_hash("f-1", base)
        self.assertEqual(h1, signoff.compute_signed_scope_hash("f-1", base))
        self.assertNotEqual(h1, signoff.compute_signed_scope_hash("f-2", base))
        changed = json.loads(json.dumps(base))
        changed["effective_skill_hash_by_role"]["flow_qa"] = "f" * 64
        self.assertNotEqual(h1,
                            signoff.compute_signed_scope_hash("f-1", changed))

    def test_delta_digest_binds_prev_kind_and_content(self):
        d1 = signoff.delta_digest("a" * 64, "allowlist_extension",
                                  {"write_allowlist": ["e2e/**"]})
        self.assertNotEqual(
            d1, signoff.delta_digest("b" * 64, "allowlist_extension",
                                     {"write_allowlist": ["e2e/**"]}))
        self.assertNotEqual(
            d1, signoff.delta_digest("a" * 64, "scope_amendment",
                                     {"write_allowlist": ["e2e/**"]}))
        self.assertNotEqual(
            d1, signoff.delta_digest("a" * 64, "allowlist_extension",
                                     {"write_allowlist": ["other/**"]}))


if __name__ == "__main__":
    unittest.main()
