"""Cluster D tests — flow.qa_loop: the qa_pending handler (pre/post-spawn
baseline asserts, per-round allowlist gate + quarantine, engine-derived
blocking gates, ledger fold, decision matrix incl. the EXPLICIT cap boundary
and dry-stop deadlock), the triage_fix_pending handler (fail-closed
dispositions, per-operation + cumulative scope gates, round-scoped eval
retry, baseline refresh), the ship_signoff_pending handler (RESULTS.md +
five-binding checkpoint), the grant_rounds / arbitrate / extend_allowlist /
ship / no_ship decision paths with their PRE-JOURNAL validators, the REAL
git revert_and_resume executor, and the engine-complete offline proof.
Hermetic: MockAdapter canned verdicts (callables make REAL commits/writes in
temp git repos), injected clock; the aidazi repo itself is never a fixture."""

import json
import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR, os.path.join(_ENGINE_KIT_DIR, "audit"),
           os.path.join(_ENGINE_KIT_DIR, "validators")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log  # noqa: E402
from adapters import MockAdapter  # noqa: E402
from flow import deliver as flow_deliver  # noqa: E402
from flow import qa_loop as flow_qa  # noqa: E402
from flow import plan_loop, signoff  # noqa: E402
from flow.deliver import (  # noqa: E402
    CHECKPOINT_FORBIDDEN_LIST_REDLINE, CHECKPOINT_SCOPE_DEVIATION)
from flow.engine import (  # noqa: E402
    CHECKPOINT_DELIVER_GATE_HARD_FAIL, CHECKPOINT_INFLIGHT_RECOVERY,
    EXIT_DONE, EXIT_ENDED, EXIT_PAUSED, FlowEngine)
from flow.ledger import (  # noqa: E402
    LEDGER_FILENAME, PHASE_QA, RoundLedger)
from flow.qa_loop import (  # noqa: E402
    CHECKPOINT_FLOW_SHIP_SIGNOFF, CHECKPOINT_QA_ALLOWLIST_VIOLATION,
    CHECKPOINT_QA_ROUND_CAP_EXCEEDED, CHECKPOINT_QA_TRIAGE_DEADLOCK)
from flow.state import (  # noqa: E402
    STATE_DONE, STATE_HALTED, STATE_QA_PENDING, STATE_SHIP_SIGNOFF_PENDING,
    STATE_TRIAGE_FIX_PENDING, FlowHardFail)
from _flow_test_support import (  # noqa: E402
    FakeClock,
    acting_qa,
    committing_deliver,
    committing_triage,
    disposition,
    flow_charter,
    git,
    make_git_repo,
    plan_verdict,
    qa_charter,
    qa_finding,
    qa_verdict,
    read_state_json,
    review_verdict,
    triage_verdict,
    write_decision,
    write_requirement,
)

FLOW_ID = "flow-d-1"


class QALoopTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.run_dir = os.path.join(self.tmp, "run")
        self.requirement = write_requirement(self.tmp)
        self.charter = qa_charter()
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
        self.qloop = flow_qa.wire(eng)
        return eng

    def base_canned(self) -> dict:
        return {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(1, []),
            ("deliver", 0): committing_deliver(
                self.repo, {"feature.txt": "delivered\n"}),
        }

    def start_flow(self, canned=None, charter=None) -> FlowEngine:
        """Fresh start → proceed → 1-round plan convergence → HUMAN plan
        sign. The next run(resume=True) drives deliver → QA …"""
        table = self.base_canned()
        table.update(canned or {})
        eng = self.engine(canned=table, charter=charter)
        self.assertEqual(eng.run(), EXIT_PAUSED)
        self.decide(eng, "proceed", name="d-proceed")
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        signoff.sign_plan(eng, signer="tester")
        return eng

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

    def ledger(self) -> RoundLedger:
        return RoundLedger.load(os.path.join(self.run_dir, LEDGER_FILENAME))

    def assert_paused_at(self, eng: FlowEngine, checkpoint_id: str):
        self.assertEqual(eng.state.state, STATE_HALTED)
        self.assertEqual(eng.state.halt["checkpoint_id"], checkpoint_id)

    def results_path(self) -> str:
        return os.path.join(self.repo, "docs", "plans", FLOW_ID, "RESULTS.md")


# =========================================================================== #
# The full accept→fix→re-verify→clean→ship loop (multi-round canned mock).
# =========================================================================== #
class HappyLoopTests(QALoopTestBase):
    def test_accept_fix_reverify_clean_ship_full_loop(self):
        eng = self.start_flow({
            ("qa", 0): acting_qa(
                self.repo,
                qa_verdict(1,
                           [qa_finding("QA-1", "P0",
                                       evidence=("feature.txt:1",)),
                            qa_finding("QA-2", "P2",
                                       evidence=("feature.txt:2",))],
                           env_failures=[{"description": "flaky DNS in the "
                                                         "sandbox",
                                          "evidence": "curl: (6)"}]),
                files={"qa/r1-notes.md": "observed defect\n"}),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("QA-1")],
                files={"feature_fix.txt": "fixed\n"}),
            ("qa", 1): qa_verdict(2, []),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_SHIP_SIGNOFF_PENDING)

        # Ledger: 2 QA rounds; QA-1 fixed with the REAL fix commit; the P2
        # never blocked (present, open, absent from the derived count).
        led = self.ledger()
        rounds = led.rounds_for(PHASE_QA)
        self.assertEqual([r.round for r in rounds], [1, 2])
        current = led.current_findings(PHASE_QA)
        self.assertEqual(current["QA-1"].status, "fixed")
        self.assertTrue(current["QA-1"].commit_ref)
        self.assertEqual(current["QA-2"].status, "open")
        self.assertEqual(current["QA-2"].severity, "P2")
        self.assertEqual(led.derived_blocking_count(PHASE_QA), 0)
        # The triage commit did NOT false-positive round 2's allowlist gate.
        self.assertEqual(self.audit_events("qa_allowlist_violation"), [])

        # Round evidence: verdict + manifest per round.
        for n in (1, 2):
            rd = os.path.join(self.run_dir, "rounds", "qa", f"round-{n:02d}")
            self.assertTrue(os.path.isfile(os.path.join(rd, "verdict.json")))
            self.assertTrue(os.path.isfile(os.path.join(rd, "manifest.json")))
        with open(os.path.join(self.run_dir, "rounds", "qa", "round-01",
                               "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertTrue(any(f["name"] == "verdict.json"
                            for f in manifest["files"]))
        self.assertTrue(manifest["artifact_manifest_hash"])

        # RESULTS.md: round table reconciles with the ledger; env failures
        # + eval evidence + diff summary present.
        with open(self.results_path(), encoding="utf-8") as fh:
            results = fh.read()
        self.assertIn("| R1 | qa | 1 | fixed 1 / rejected 0 / resolved 0 "
                      "| 0 |", results)
        self.assertIn("| R2 | qa | 0 | fixed 0 / rejected 0 / resolved 0 "
                      "| 0 |", results)
        self.assertIn("| **合计** | qa | 1 | 1 | 0 |", results)
        self.assertIn("qa-env-r1-1: flaky DNS in the sandbox", results)
        self.assertIn("deliver-s", results)
        self.assertIn("feature.txt", results)
        # QA's evidence stays GENUINELY uncommitted (the triage staged only
        # its own fix paths) and is honestly surfaced in the worktree
        # section of the diff summary.
        self.assertNotIn("qa/r1-notes.md",
                         git(self.repo, "ls-files").splitlines())
        self.assertIn("qa/r1-notes.md", results)

        # The ship checkpoint context carries the five binding values.
        cp = os.path.join(self.run_dir, eng.state.halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            body = fh.read()
        for needle in ("effective_signoff_digest", "final_head", "plan_sha",
                       "ledger_digest", "results_sha", "--sign-ship"):
            self.assertIn(needle, body)

        # Human ship: --sign-ship semantics (author from live state, ingest).
        decision, dpath = flow_qa.sign_ship(eng, signer="tester")
        self.assertEqual(
            set(decision["action"]),
            {"kind", "effective_signoff_digest", "final_head", "plan_sha",
             "ledger_digest", "results_sha"})
        eng.ingest_decision(dpath)
        self.assertEqual(eng.run(resume=True), EXIT_DONE)
        self.assertEqual(eng.state.state, STATE_DONE)
        shipped = self.audit_events("flow_shipped")
        self.assertEqual(len(shipped), 1)
        self.assertEqual(shipped[0]["payload"]["signer"], "tester")
        consumed = os.path.join(self.run_dir, "checkpoints", "consumed",
                                f"{decision['decision_digest']}.json")
        self.assertTrue(os.path.isfile(consumed))

        # Audit chain stays verifiable end-to-end; state round-trips.
        ledger_file = os.path.join(self.run_dir, "audit",
                                   f"flow-{FLOW_ID}.jsonl")
        self.assertTrue(audit_log.verify_chain(ledger_file).ok)
        self.assertEqual(read_state_json(self.run_dir)["state"], "done")

    def test_p2_only_round_is_a_pass_and_ships(self):
        eng = self.start_flow({
            ("qa", 0): qa_verdict(1, [qa_finding("QA-9", "P2")]),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        led = self.ledger()
        self.assertEqual(led.current_findings(PHASE_QA)["QA-9"].status, "open")
        self.assertEqual(led.derived_blocking_count(PHASE_QA), 0)

    def test_qa_spawn_refused_without_write_allowlist(self):
        charter = flow_charter()  # no tooling.qa.write_allowlist
        eng = self.start_flow(charter=charter)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("refuses to spawn QA", eng.state.halt["reason"])
        self.assertEqual(self.adapters["qa"].history, [])

    def test_blocking_count_mismatch_gate_fails(self):
        eng = self.start_flow({
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0")], blocking=0,
                                  decision="fail"),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("self-reported blocking_count", eng.state.halt["reason"])
        self.assertEqual(self.ledger().rounds_for(PHASE_QA), [])

    def test_decision_contradicting_derived_count_gate_fails(self):
        eng = self.start_flow({
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0")],
                                  decision="pass", blocking=1),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("contradicts", eng.state.halt["reason"])

    def test_declared_but_missing_artifact_gate_fails(self):
        eng = self.start_flow({
            ("qa", 0): qa_verdict(1, [], artifacts=["qa/ghost-evidence.txt"]),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("does not exist", eng.state.halt["reason"])

    def test_absolute_report_dir_artifact_paths_are_relativized(self):
        # E2E P0-4: 2/2 real QA sessions echoed the ENGINE-INJECTED absolute
        # report dir back in artifacts[] — a fail-closed refusal quarantined
        # perfect PASS verdicts and made ship unreachable. Relativizing a
        # path the engine itself handed out is safe and lossless.
        report_dir = os.path.join(self.run_dir, "rounds", "qa", "round-01")

        def qa_with_abs_artifacts(role, prompt, schema):
            os.makedirs(report_dir, exist_ok=True)
            with open(os.path.join(report_dir, "session-log.md"), "w") as fh:
                fh.write("executed repro transcript\n")
            return qa_verdict(1, [], artifacts=[
                os.path.join(report_dir, "session-log.md"),  # abs file
                report_dir,                                  # the dir itself
                os.path.join(self.repo, "feature.txt"),      # abs repo path
            ])
        eng = self.start_flow({("qa", 0): qa_with_abs_artifacts})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        with open(os.path.join(self.run_dir, "rounds", "qa", "round-01",
                               "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        names = {f["name"] for f in manifest["files"]}
        self.assertIn("session-log.md", names)   # relativized to report dir
        self.assertIn("feature.txt", names)      # relativized to the repo
        self.assertFalse(any(os.path.isabs(n) for n in names))

    def test_foreign_absolute_artifact_path_still_refused(self):
        eng = self.start_flow({
            ("qa", 0): qa_verdict(1, [], artifacts=["/etc/hosts"]),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("absolute path", eng.state.halt["reason"])

    def test_declared_artifact_is_hashed_into_the_manifest(self):
        eng = self.start_flow({
            ("qa", 0): acting_qa(
                self.repo,
                qa_verdict(1, [], artifacts=["qa/evidence.txt"]),
                files={"qa/evidence.txt": "real log tail\n"}),
        })
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        with open(os.path.join(self.run_dir, "rounds", "qa", "round-01",
                               "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        names = {f["name"] for f in manifest["files"]}
        self.assertIn("qa/evidence.txt", names)


# =========================================================================== #
# Cap boundary ×2 + grant_rounds + dry-stop (the explicit boundary tests).
# =========================================================================== #
class CapBoundaryTests(QALoopTestBase):
    def three_round_fail_canned(self) -> dict:
        return {
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0")]),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("F1")],
                files={"fix1.txt": "attempt 1\n"}),
            ("qa", 1): qa_verdict(2, [qa_finding("F1", "P0")]),
            ("triage", 1): committing_triage(
                self.repo, 2, [disposition("F1")],
                files={"fix2.txt": "attempt 2\n"}),
            ("qa", 2): qa_verdict(3, [qa_finding("F1", "P0")]),
        }

    def test_third_round_fail_fires_cap_exceeded_not_deadlock(self):
        eng = self.start_flow(self.three_round_fail_canned())
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        # At round 3 the dry-stop accumulator is ALSO ≥ threshold — the
        # EXPLICIT cap boundary takes precedence (PLAN §4.2).
        self.assert_paused_at(eng, CHECKPOINT_QA_ROUND_CAP_EXCEEDED)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_TRIAGE_FIX_PENDING)
        self.assertEqual(eng.state.qa_round, 3)
        events = self.audit_events("qa_round_cap_exceeded")
        self.assertEqual(events[0]["payload"]["cap"], 3)
        self.assertEqual(events[0]["payload"]["open_blocking"], ["F1"])

    def test_third_round_clean_ships(self):
        canned = self.three_round_fail_canned()
        canned[("qa", 2)] = qa_verdict(3, [])
        eng = self.start_flow(canned)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(eng.state.qa_round, 3)

    def test_grant_rounds_resumes_a_fourth_round_then_dry_stop_deadlocks(self):
        canned = self.three_round_fail_canned()
        canned[("triage", 2)] = committing_triage(
            self.repo, 3, [disposition("F1")], files={"fix3.txt": "a3\n"})
        canned[("qa", 3)] = qa_verdict(4, [qa_finding("F1", "P0")])
        eng = self.start_flow(canned)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_ROUND_CAP_EXCEEDED)
        self.decide(eng, "grant_rounds", name="d-grant",
                    action_fields={"additional_rounds": 2,
                                   "rationale": "one structural root cause "
                                                "remains; two more rounds "
                                                "justified"})
        # The grant + its written justification are state-visible.
        self.assertEqual(eng.state.state, STATE_TRIAGE_FIX_PENDING)
        self.assertEqual(eng.state.qa_loop["granted_rounds"], 2)
        self.assertEqual(eng.state.qa_loop["grants"][0]["rationale"],
                         "one structural root cause remains; two more rounds "
                         "justified")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        # Round 4 ran (cap now 5) and its no-new-finding FAIL trips dry-stop.
        self.assert_paused_at(eng, CHECKPOINT_QA_TRIAGE_DEADLOCK)
        self.assertIn("dry-stop", eng.state.halt["reason"])
        self.assertEqual(eng.state.qa_round, 4)


# =========================================================================== #
# reject → QA re-raise → contested → deadlock → arbitrate.
# =========================================================================== #
class DeadlockTests(QALoopTestBase):
    def contested_canned(self) -> dict:
        return {
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0")]),
            ("triage", 0): committing_triage(
                self.repo, 1,
                [disposition("F1", "rejected",
                             rationale="works as designed per PLAN §3")]),
            ("qa", 1): qa_verdict(2, [qa_finding("F1", "P0")]),
        }

    def drive_to_deadlock(self, extra=None) -> FlowEngine:
        canned = self.contested_canned()
        canned.update(extra or {})
        eng = self.start_flow(canned)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_TRIAGE_DEADLOCK)
        return eng

    def test_reraised_rejection_is_contested_and_deadlocks(self):
        eng = self.drive_to_deadlock()
        self.assertIn("contested", eng.state.halt["reason"])
        led = self.ledger()
        rec = led.current_findings(PHASE_QA)["F1"]
        self.assertEqual(rec.status, "contested")
        self.assertIn("works as designed", rec.rationale)
        ev = self.audit_events("qa_triage_deadlock")
        self.assertEqual(ev[0]["payload"]["contested"], ["F1"])

    def test_arbitrate_fix_required_reopens_and_the_loop_closes(self):
        eng = self.drive_to_deadlock(extra={
            ("triage", 1): committing_triage(
                self.repo, 2, [disposition("F1")],
                files={"arbitrated_fix.txt": "fixed after arbitration\n"}),
            ("qa", 2): qa_verdict(3, []),
        })
        self.decide(eng, "arbitrate", name="d-arb", action_fields={
            "resolutions": [{"finding_id": "F1",
                             "resolution": "fix_required",
                             "rationale": "the defect is real; fix it"}]})
        self.assertEqual(eng.state.state, STATE_TRIAGE_FIX_PENDING)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        # Round-3-clean at the cap boundary ships (never cap-exceeds).
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        led = self.ledger()
        self.assertEqual(led.current_findings(PHASE_QA)["F1"].status, "fixed")

    def test_arbitrate_rejection_upheld_routes_straight_to_ship(self):
        eng = self.drive_to_deadlock()
        self.decide(eng, "arbitrate", name="d-arb2", action_fields={
            "resolutions": [{"finding_id": "F1",
                             "resolution": "rejection_upheld",
                             "rationale": "the rejection rationale stands"}]})
        self.assertEqual(eng.state.state, STATE_SHIP_SIGNOFF_PENDING)
        led = self.ledger()
        rec = led.current_findings(PHASE_QA)["F1"]
        self.assertEqual(rec.status, "resolved")
        self.assertIn("rationale stands", rec.rationale)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)

    def test_arbitrate_must_cover_every_presented_finding(self):
        canned = {
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0"),
                                      qa_finding("F2", "P0",
                                                 evidence=("src/app.py:2",))]),
            ("triage", 0): committing_triage(
                self.repo, 1,
                [disposition("F1", "rejected"),
                 disposition("F2", "rejected")]),
            ("qa", 1): qa_verdict(2, [qa_finding("F1", "P0"),
                                      qa_finding("F2", "P0",
                                                 evidence=("src/app.py:2",))]),
        }
        eng = self.start_flow(canned)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_TRIAGE_DEADLOCK)
        journal_before = len(eng.state.decision_journal)
        with self.assertRaises(FlowHardFail) as ctx:
            self.decide(eng, "arbitrate", name="d-miss", action_fields={
                "resolutions": [{"finding_id": "F1",
                                 "resolution": "rejection_upheld",
                                 "rationale": "r"}]})
        self.assertIn("missing resolution", ctx.exception.reason)
        with self.assertRaises(FlowHardFail) as ctx:
            self.decide(eng, "arbitrate", name="d-unk", action_fields={
                "resolutions": [
                    {"finding_id": "F1", "resolution": "rejection_upheld",
                     "rationale": "r"},
                    {"finding_id": "F2", "resolution": "rejection_upheld",
                     "rationale": "r"},
                    {"finding_id": "NOPE", "resolution": "fix_required",
                     "rationale": "r"}]})
        self.assertIn("not up for arbitration", ctx.exception.reason)
        # Pre-journal refusals: nothing was journaled, the pause stays live.
        self.assertEqual(len(eng.state.decision_journal), journal_before)
        self.assert_paused_at(eng, CHECKPOINT_QA_TRIAGE_DEADLOCK)


# =========================================================================== #
# Triage disposition gates + eval retry.
# =========================================================================== #
class TriageGateTests(QALoopTestBase):
    def one_p0_canned(self) -> dict:
        return {("qa", 0): qa_verdict(1, [qa_finding("F1", "P0")])}

    def drive_to_hard_fail(self, triage_canned) -> FlowEngine:
        canned = self.one_p0_canned()
        canned[("triage", 0)] = triage_canned
        eng = self.start_flow(canned)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        return eng

    def test_unknown_disposition_key_gate_fails(self):
        eng = self.drive_to_hard_fail(
            triage_verdict(1, [disposition("NOPE")], None))
        self.assertIn("UNKNOWN finding id", eng.state.halt["reason"])

    def test_missing_disposition_for_open_blocking_gate_fails(self):
        canned = {
            ("qa", 0): qa_verdict(1, [qa_finding("F1", "P0"),
                                      qa_finding("F2", "P1",
                                                 evidence=("src/app.py:9",))]),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("F1")],
                files={"fix.txt": "partial\n"}),
        }
        eng = self.start_flow(canned)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("missing a disposition", eng.state.halt["reason"])
        self.assertIn("F2", eng.state.halt["reason"])

    def test_all_rejected_with_a_commit_ref_gate_fails(self):
        eng = self.drive_to_hard_fail(committing_triage(
            self.repo, 1, [disposition("F1", "rejected")],
            files={"sneaky.txt": "why is this here\n"}))
        self.assertIn("changes nothing", eng.state.halt["reason"])

    def test_accepted_without_a_commit_ref_gate_fails(self):
        eng = self.drive_to_hard_fail(
            triage_verdict(1, [disposition("F1")], None))
        self.assertIn("no fix commit_ref", eng.state.halt["reason"])

    def test_commit_ref_predating_the_round_baseline_gate_fails(self):
        def stale_commit(role, prompt, schema):
            sha = git(self.repo, "rev-parse", "HEAD").strip()
            return triage_verdict(1, [disposition("F1")], sha)
        eng = self.drive_to_hard_fail(stale_commit)
        self.assertIn("predates", eng.state.halt["reason"])

    def test_uncommitted_triage_work_gate_fails(self):
        eng = self.drive_to_hard_fail(committing_triage(
            self.repo, 1, [disposition("F1")],
            files={"fix.txt": "fixed\n"},
            leave_dirty={"halfdone.txt": "oops\n"}))
        self.assertIn("halfdone.txt", eng.state.halt["reason"])

    def test_triage_scope_gate_fires_on_do_not_touch_hit(self):
        canned = self.one_p0_canned()
        canned[("triage", 0)] = committing_triage(
            self.repo, 1, [disposition("F1")],
            files={"src/legacy/old.py": "touched the frozen surface\n"})
        eng = self.start_flow(canned)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_SCOPE_DEVIATION)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_TRIAGE_FIX_PENDING)
        ev = self.audit_events("scope_deviation")
        self.assertEqual(ev[0]["payload"]["phase"], "triage-per-operation")

    def test_triage_protected_surface_hit_fires_forbidden_list_redline(self):
        # G2 P1-1: the triage gates share the deliver classification — a
        # Tier-0 (protected-baseline) triage commit fires redline, not
        # scope_deviation.
        canned = self.one_p0_canned()
        canned[("triage", 0)] = committing_triage(
            self.repo, 1, [disposition("F1")],
            files={"governance/evil.md": "tier-0 triage write\n"})
        eng = self.start_flow(canned)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FORBIDDEN_LIST_REDLINE)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_TRIAGE_FIX_PENDING)
        self.assertEqual(self.audit_events("scope_deviation"), [])
        ev = self.audit_events("forbidden_list_redline")
        self.assertEqual(ev[0]["payload"]["phase"], "triage-per-operation")
        self.assertIn({"path": "governance/evil.md", "surface": "governance"},
                      ev[0]["payload"]["protected_hits"])

    def _marker_eval_charter(self) -> dict:
        charter = qa_charter()
        charter["tooling"]["eval"] = {
            "cmd": 'test ! -f "$EVAL_REPO_DIR/fail.marker"'}
        return charter

    def _failing_then_fixed_triage(self):
        def attempt_1(role, prompt, schema):
            for rel, content in (("fix.txt", "fixed\n"),
                                 ("fail.marker", "eval will fail\n")):
                with open(os.path.join(self.repo, rel), "w") as fh:
                    fh.write(content)
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-q", "-m", "fix(scope): attempt 1")
            sha = git(self.repo, "rev-parse", "HEAD").strip()
            return triage_verdict(1, [disposition("F1")], sha)

        def attempt_2(role, prompt, schema):
            git(self.repo, "rm", "-q", "fail.marker")
            git(self.repo, "commit", "-q", "-m", "fix(scope): attempt 2")
            sha = git(self.repo, "rev-parse", "HEAD").strip()
            return triage_verdict(1, [disposition("F1")], sha)
        return attempt_1, attempt_2

    def test_triage_eval_gate_retries_once_with_the_failure_tail(self):
        a1, a2 = self._failing_then_fixed_triage()
        canned = self.one_p0_canned()
        canned[("triage", 0)] = a1
        canned[("triage", 1)] = a2
        canned[("qa", 1)] = qa_verdict(2, [])
        eng = self.start_flow(canned, charter=self._marker_eval_charter())
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        armed = [e for e in self.audit_events("eval_retry_armed")
                 if e["payload"].get("phase") == "triage"]
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0]["payload"]["round"], 1)
        # The successful round cleared its round-scoped retry latch.
        self.assertNotIn("triage_eval_retry_round", eng.state.qa_loop)
        # Two triage spawns; the retry prompt carried the retry marker.
        triage_prompts = [h["prompt"] for h in
                          self.adapters["deliver"].history
                          if h["role"] == "triage"]
        self.assertEqual(len(triage_prompts), 2)
        self.assertIn("SINGLE bounded retry", triage_prompts[1])
        self.assertNotIn("SINGLE bounded retry", triage_prompts[0])

    def test_triage_eval_second_failure_hard_fails(self):
        a1, _a2 = self._failing_then_fixed_triage()

        def still_failing(role, prompt, schema):
            sha = git(self.repo, "rev-parse", "HEAD").strip()
            return triage_verdict(1, [disposition("F1")], sha)
        canned = self.one_p0_canned()
        canned[("triage", 0)] = a1
        canned[("triage", 1)] = still_failing
        eng = self.start_flow(canned, charter=self._marker_eval_charter())
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("triage eval gate", eng.state.halt["reason"])
        # The retry stays burned for this round in the persisted state.
        self.assertEqual(eng.state.qa_loop["triage_eval_retry_round"], 1)


# =========================================================================== #
# Post-QA baseline asserts (reset-bypass fix, R2 P0-1 / R3 P0-2).
# =========================================================================== #
class PostQABaselineTests(QALoopTestBase):
    def drive_with_git_ops(self, git_ops) -> FlowEngine:
        eng = self.start_flow({
            ("qa", 0): acting_qa(self.repo, qa_verdict(1, []),
                                 git_ops=git_ops),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        return eng

    def test_backward_reset_rejected_before_verdict_consume(self):
        eng = self.drive_with_git_ops([("reset", "--hard", "-q", "HEAD^")])
        self.assertIn("head_oid", eng.state.halt["reason"])
        self.assertIn("post-QA-spawn", eng.state.halt["reason"])
        self.assertEqual(self.ledger().rounds_for(PHASE_QA), [])

    def test_rewritten_history_amend_rejected(self):
        eng = self.drive_with_git_ops(
            [("commit", "--amend", "-q", "-m", "rewritten")])
        self.assertIn("head_oid", eng.state.halt["reason"])

    def test_detached_head_rejected(self):
        eng = self.drive_with_git_ops([("checkout", "-q", "--detach")])
        self.assertIn("detached", eng.state.halt["reason"])

    def test_same_oid_branch_switch_rejected(self):
        eng = self.drive_with_git_ops([("checkout", "-q", "-b", "sneaky")])
        self.assertIn("symbolic_ref", eng.state.halt["reason"])

    def test_qa_adapter_error_then_retry_over_moved_workspace_escalates(self):
        # No canned qa response ⇒ AdapterError at the qa spawn (mutating
        # role): the in-flight op stays OPEN behind the hard-fail pause; a
        # human retry over a MOVED workspace refuses into inflight_recovery
        # (the same machinery as deliver — Cluster A note).
        eng = self.start_flow({})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertEqual(eng.state.in_flight_op.role, "qa")
        with open(os.path.join(self.repo, "meddled.txt"), "w") as fh:
            fh.write("moved while down\n")
        self.decide(eng, "retry", name="d-retry")
        self.assert_paused_at(eng, CHECKPOINT_INFLIGHT_RECOVERY)


# =========================================================================== #
# Allowlist violation matrix (quarantine + revert / extend paths).
# =========================================================================== #
class AllowlistViolationTests(QALoopTestBase):
    def drive_to_violation(self, *, files=None, git_ops=None,
                           verdict=None) -> FlowEngine:
        eng = self.start_flow({
            ("qa", 0): acting_qa(self.repo,
                                 verdict or qa_verdict(1, []),
                                 files=files, git_ops=git_ops),
            # A post-revert RE-RUN is still round 1 (the fold never landed).
            ("qa", 1): qa_verdict(1, []),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_ALLOWLIST_VIOLATION)
        return eng

    def test_tracked_functional_edit_quarantines_the_verdict(self):
        eng = self.drive_to_violation(
            files={"src/app.py": "print('tampered')\n"})
        quar = eng.state.qa_loop["quarantined_verdict"]
        self.assertEqual(quar["round"], 1)
        self.assertTrue(os.path.isfile(
            os.path.join(self.run_dir, quar["path"])))
        # NOT triaged, NOT folded.
        self.assertEqual(self.ledger().rounds_for(PHASE_QA), [])
        ev = self.audit_events("qa_allowlist_violation")
        self.assertIn("src/app.py", ev[0]["payload"]["out_of_scope"])
        self.assertIn({"path": "src/app.py", "surface": "qa_do_not_touch"},
                      ev[0]["payload"]["protected_hits"])
        # The checkpoint body names the paths + the revert target.
        cp = os.path.join(self.run_dir, eng.state.halt["checkpoint_path"])
        with open(cp, encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("src/app.py", body)
        self.assertIn("QUARANTINED", body)
        self.assertIn(eng.state.qa_round_baseline.head_oid, body)

    def test_untracked_functional_file_violates(self):
        eng = self.drive_to_violation(files={"lib/new.py": "sneak\n"})
        ev = self.audit_events("qa_allowlist_violation")
        self.assertIn("lib/new.py", ev[0]["payload"]["out_of_scope"])

    def test_unexpected_qa_commit_routes_to_the_violation_gate(self):
        eng = self.drive_to_violation(
            files={"qa/report.md": "r\n"},
            git_ops=[("add", "-A"),
                     ("commit", "-q", "-m", "qa should never commit")])
        ev = self.audit_events("qa_allowlist_violation")
        self.assertEqual(ev[0]["payload"]["unexpected_commits"], 1)

    def test_revert_and_resume_restores_and_reruns_the_round(self):
        eng = self.drive_to_violation(
            files={"src/app.py": "print('tampered')\n",
                   "lib/sneak.py": "x\n"})
        target = eng.state.qa_round_baseline.to_dict()
        self.decide(eng, "revert_and_resume", name="d-revert",
                    action_fields={"target_fingerprint": target})
        # The REAL git effect ran: tracked content restored, untracked gone.
        with open(os.path.join(self.repo, "src", "app.py")) as fh:
            self.assertEqual(fh.read(), "print('v1')\n")
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, "lib", "sneak.py")))
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        self.assertNotIn("quarantined_verdict", eng.state.qa_loop)
        entry = eng.state.decision_journal[-1]
        self.assertEqual(entry.effect_journal[-1].status, "done")
        self.assertEqual(entry.effect_journal[-1].post_fingerprint.to_dict(),
                         target)
        self.assertTrue(self.audit_events("revert_executed"))
        # The round re-runs with a FRESH QA spawn and closes clean.
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(
            len([h for h in self.adapters["qa"].history
                 if h["role"] == "qa"]), 2)

    def test_revert_decision_with_unknown_target_oid_refused(self):
        eng = self.drive_to_violation(files={"lib/new.py": "sneak\n"})
        target = eng.state.qa_round_baseline.to_dict()
        target["head_oid"] = "a" * 40
        journal_before = len(eng.state.decision_journal)
        with self.assertRaises(FlowHardFail) as ctx:
            self.decide(eng, "revert_and_resume", name="d-bad",
                        action_fields={"target_fingerprint": target})
        self.assertIn("not a commit in this repo", ctx.exception.reason)
        self.assertEqual(len(eng.state.decision_journal), journal_before)

    def test_extend_allowlist_releases_the_quarantine_without_respawn(self):
        eng = self.drive_to_violation(
            files={"notes/extra.md": "harmless side notes\n"})
        base_digest = signoff.effective_digest(signoff.load_signoff(eng))
        self.decide(eng, "extend_allowlist", name="d-extend",
                    action_fields={
                        "allowlist_delta": ["qa/**", "notes/**"],
                        "rationale": "QA side notes are legitimate evidence"})
        # The SIGNED delta moved the authority chain head.
        doc = signoff.load_signoff(eng)
        self.assertEqual(len(doc["deltas"]), 1)
        self.assertEqual(doc["deltas"][0]["kind"], "allowlist_extension")
        self.assertEqual(doc["deltas"][0]["content"]["write_allowlist"],
                         ["qa/**", "notes/**"])
        self.assertNotEqual(signoff.effective_digest(doc), base_digest)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        # Resume: the guard re-runs clean under the extended authority and
        # the quarantined verdict is RELEASED — no second QA spawn.
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(
            len([h for h in self.adapters["qa"].history
                 if h["role"] == "qa"]), 1)
        self.assertTrue(self.audit_events("qa_quarantine_released"))
        self.assertEqual(len(self.ledger().rounds_for(PHASE_QA)), 1)

    def test_round2_revert_with_exempt_artifacts_in_baseline_succeeds(self):
        # Verification probe D5 (P1-1a): the round-2 baseline's fingerprint
        # hashes QA's uncommitted exempt evidence; the revert must PRESERVE
        # exactly the inventoried artifacts (a blanket clean destroyed them
        # and made the declared target unreachable forever).
        eng = self.start_flow({
            ("qa", 0): acting_qa(
                self.repo, qa_verdict(1, [qa_finding("QA-1", "P0")]),
                files={"qa/r1-notes.md": "evidence\n"}),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("QA-1")],
                files={"fix.txt": "fixed\n"}),
            ("qa", 1): acting_qa(self.repo, qa_verdict(2, []),
                                 files={"src/evil2.py": "evil\n"}),
            ("qa", 2): qa_verdict(2, []),  # the round-2 RE-RUN
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_ALLOWLIST_VIOLATION)
        # The baseline capture recorded the exempt-path inventory.
        self.assertEqual(
            list(eng.state.qa_loop["baseline_exempt_paths"]),
            ["qa/r1-notes.md"])
        target = eng.state.qa_round_baseline.to_dict()
        self.decide(eng, "revert_and_resume", name="d-revert-d5",
                    action_fields={"target_fingerprint": target})
        # Applied CLEANLY: the evidence survives byte-exact, the violating
        # write is gone, and the post-fingerprint verified the target.
        with open(os.path.join(self.repo, "qa", "r1-notes.md")) as fh:
            self.assertEqual(fh.read(), "evidence\n")
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, "src", "evil2.py")))
        entry = eng.state.decision_journal[-1]
        self.assertEqual(entry.phase, "consumed")
        self.assertEqual(entry.effect_journal[-1].status, "done")
        self.assertEqual(entry.effect_journal[-1].post_fingerprint.to_dict(),
                         target)
        self.assertEqual(eng.state.state, STATE_QA_PENDING)
        self.assertNotIn("quarantined_verdict", eng.state.qa_loop)
        # The round RE-RUNS with a fresh spawn and closes clean.
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(
            len([h for h in self.adapters["qa"].history
                 if h["role"] == "qa"]), 3)  # r1, r2-violating, r2-rerun

    def test_crash_interrupted_revert_discards_quarantine_and_respawns(self):
        # Verification probe D6 (P1-2): a crash between the revert effect
        # and the applied persist lands the human's revert on the
        # inflight_recovery pause — the quarantined verdict must STILL be
        # discarded (action-kind keyed + workspace-epoch stamp) and the
        # round must re-run with a fresh spawn; the tainted verdict is
        # never laundered back in.
        eng = self.drive_to_violation(files={"src/evil.py": "evil\n"})
        target = eng.state.qa_round_baseline.to_dict()

        class Crash(RuntimeError):
            pass

        def crashing_applier(entry):
            raise Crash("crash after effect execution, before apply")
        eng._decision_appliers["revert_and_resume"] = crashing_applier
        with self.assertRaises(Crash):
            self.decide(eng, "revert_and_resume", name="d-revert-d6",
                        action_fields={"target_fingerprint": target})
        # The revert effect DID land before the crash.
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, "src", "evil.py")))
        # Rebuild over the same run home: the half-done effect escalates.
        eng2 = self.engine({})
        rc2 = eng2.run(resume=True)
        self.assertEqual(rc2, EXIT_PAUSED)
        self.assert_paused_at(eng2, CHECKPOINT_INFLIGHT_RECOVERY)
        # The human resolves the RECOVERY pause with the same revert —
        # the quarantine is discarded on the action KIND, not the
        # checkpoint id (audited), and the flow re-enters qa_pending.
        self.decide(eng2, "revert_and_resume", name="d-revert-d6b",
                    action_fields={"target_fingerprint": target})
        self.assertEqual(eng2.state.state, STATE_QA_PENDING)
        self.assertNotIn("quarantined_verdict", eng2.state.qa_loop)
        self.assertTrue(any(
            "revert_and_resume applied" in e["payload"].get("reason", "")
            for e in self.audit_events("qa_quarantine_discarded")))
        # Fresh spawn on the re-run; the tainted verdict never reconsumed.
        eng3 = self.engine({("qa", 0): qa_verdict(1, [])})
        rc3 = eng3.run(resume=True)
        self.assertEqual(rc3, EXIT_PAUSED)
        self.assert_paused_at(eng3, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(self.audit_events("qa_quarantine_reconsume"), [])
        qa_spawns = [e for e in self.audit_events("spawn")
                     if e["payload"].get("role") == "qa"]
        self.assertEqual(len(qa_spawns), 2)

    def test_unreproducible_revert_escalates_resumably_then_respawns(self):
        # P1-1(b) at the QA gate: an inventoried artifact whose CONTENT was
        # modified after the baseline makes the target unreproducible — the
        # post-fingerprint mismatch must be a RESUMABLE inflight_recovery
        # (the old path baked 'halted' into halt_resume_state and a human
        # retry dead-ended as rc11 with the quarantine stranded), with the
        # evidence left intact; a respawn resolution then re-runs the round
        # and the workspace-epoch stamp discards the stale quarantine.
        eng = self.start_flow({
            ("qa", 0): acting_qa(
                self.repo, qa_verdict(1, [qa_finding("QA-1", "P0")]),
                files={"qa/r1-notes.md": "evidence v1\n"}),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("QA-1")],
                files={"fix.txt": "fixed\n"}),
            ("qa", 1): acting_qa(self.repo, qa_verdict(2, []),
                                 files={"src/evil2.py": "evil\n"}),
            ("qa", 2): qa_verdict(2, []),
        })
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_QA_ALLOWLIST_VIOLATION)
        target = eng.state.qa_round_baseline.to_dict()
        # The inventoried evidence is MODIFIED while the pause is open —
        # the recorded target is now unreproducible.
        with open(os.path.join(self.repo, "qa", "r1-notes.md"), "w") as fh:
            fh.write("evidence TAMPERED\n")
        self.decide(eng, "revert_and_resume", name="d-revert-mm",
                    action_fields={"target_fingerprint": target})
        self.assert_paused_at(eng, CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(eng.state.halt["halt_resume_state"],
                         STATE_QA_PENDING)
        self.assertIn("post-fingerprint mismatch", eng.state.halt["reason"])
        # Evidence intact (never deleted), the violating write gone.
        self.assertTrue(os.path.isfile(
            os.path.join(self.repo, "qa", "r1-notes.md")))
        self.assertFalse(os.path.exists(
            os.path.join(self.repo, "src", "evil2.py")))
        # Human respawn → the epoch stamp discards the stale quarantine and
        # the round re-runs with a fresh spawn.
        self.decide(eng, "respawn", name="d-respawn-mm")
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertEqual(self.audit_events("qa_quarantine_reconsume"), [])
        self.assertTrue(any(
            "workspace moved" in e["payload"].get("reason", "")
            for e in self.audit_events("qa_quarantine_discarded")))
        self.assertEqual(
            len([h for h in self.adapters["qa"].history
                 if h["role"] == "qa"]), 3)

    def test_extend_allowlist_delta_must_be_complete(self):
        eng = self.drive_to_violation(
            files={"notes/extra.md": "harmless side notes\n"})
        journal_before = len(eng.state.decision_journal)
        with self.assertRaises(FlowHardFail) as ctx:
            self.decide(eng, "extend_allowlist", name="d-partial",
                        action_fields={
                            "allowlist_delta": ["notes/**"],
                            "rationale": "forgot the original entries"})
        self.assertIn("COMPLETE effective allowlist", ctx.exception.reason)
        self.assertIn("qa/**", ctx.exception.reason)
        self.assertEqual(len(eng.state.decision_journal), journal_before)
        self.assertEqual(
            signoff.load_signoff(eng).get("deltas"), [])


# =========================================================================== #
# Ship binding verification + replay + no_ship.
# =========================================================================== #
class ShipTests(QALoopTestBase):
    def drive_to_ship_gate(self) -> FlowEngine:
        eng = self.start_flow({("qa", 0): qa_verdict(1, [])})
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        return eng

    def test_happy_ship_binds_all_five_and_dones(self):
        eng = self.drive_to_ship_gate()
        decision, dpath = flow_qa.sign_ship(eng, signer="human")
        live, problems = flow_qa.live_ship_bindings(eng)
        self.assertEqual(problems, [])
        for key in ("effective_signoff_digest", "final_head", "plan_sha",
                    "ledger_digest", "results_sha"):
            self.assertEqual(decision["action"][key], live[key])
        eng.ingest_decision(dpath)
        self.assertEqual(eng.run(resume=True), EXIT_DONE)
        self.assertEqual(eng.state.state, STATE_DONE)

    def test_each_binding_mismatch_is_rejected(self):
        eng = self.drive_to_ship_gate()
        live, _problems = flow_qa.live_ship_bindings(eng)
        tampers = {
            "effective_signoff_digest": "f" * 64,
            "final_head": {"oid": "a" * 40, "ref": live["final_head"]["ref"]},
            "plan_sha": "e" * 64,
            "ledger_digest": "d" * 64,
            "results_sha": "c" * 64,
        }
        for key, bad in tampers.items():
            action = {k: v for k, v in live.items()}
            action[key] = bad
            journal_before = len(eng.state.decision_journal)
            with self.assertRaises(FlowHardFail) as ctx:
                self.decide(eng, "ship", name=f"d-ship-{key}",
                            action_fields=action)
            self.assertIn("binding mismatch", ctx.exception.reason)
            self.assertIn(key, ctx.exception.reason)
            self.assertEqual(len(eng.state.decision_journal), journal_before)
            self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)

    def test_delta_appended_after_authoring_invalidates_the_ship_decision(self):
        eng = self.drive_to_ship_gate()
        _decision, dpath = flow_qa.sign_ship(eng, signer="human")
        # A signed authority delta lands AFTER the ship decision was
        # authored: the chain head moves, the stale decision must be REFUSED
        # (replay-proof, R3 P0-3).
        signoff.append_delta(
            eng, kind="allowlist_extension",
            content={"write_allowlist": ["qa/**", "late/**"]},
            signer="human")
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dpath)
        self.assertIn("stale ship decision", ctx.exception.reason)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)
        self.assertNotEqual(eng.state.state, STATE_DONE)

    def test_no_ship_halts_terminal_rc11(self):
        eng = self.drive_to_ship_gate()
        dp = os.path.join(self.tmp, "d-noship.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "no_ship",
                       action_fields={"rationale": "found a market blocker"})
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_ENDED)
        self.assertEqual(eng.state.state, STATE_HALTED)
        self.assertIn("found a market blocker", eng.state.halt["reason"])
        self.assertEqual(eng.state.halt["halt_resume_state"], "")

    def test_uncommitted_tracked_edit_blocks_ship_signing(self):
        # D-P2-2: an uncommitted tracked edit between the rc10 pause and
        # the signing act is invisible to all five bindings — signing
        # refuses until the human commits or reverts it.
        eng = self.drive_to_ship_gate()
        with open(os.path.join(self.repo, "feature.txt"), "a") as fh:
            fh.write("sneaky post-QA edit\n")
        with self.assertRaises(FlowHardFail) as ctx:
            flow_qa.sign_ship(eng, signer="human")
        self.assertIn("commit or revert", ctx.exception.reason)
        self.assertIn("feature.txt", ctx.exception.reason)
        # Reverting the edit unblocks the signing act.
        git(self.repo, "checkout", "-q", "--", "feature.txt")
        decision, dpath = flow_qa.sign_ship(eng, signer="human")
        eng.ingest_decision(dpath)
        self.assertEqual(eng.run(resume=True), EXIT_DONE)

    def test_dirt_between_authoring_and_ingest_refused_at_consume(self):
        # The consume path re-checks (a provided decision file bypasses
        # sign_ship; dirt can also appear after authoring).
        eng = self.drive_to_ship_gate()
        _decision, dpath = flow_qa.sign_ship(eng, signer="human")
        with open(os.path.join(self.repo, "feature.txt"), "a") as fh:
            fh.write("dirt after authoring\n")
        journal_before = len(eng.state.decision_journal)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dpath)
        self.assertIn("commit or revert", ctx.exception.reason)
        self.assertEqual(len(eng.state.decision_journal), journal_before)
        self.assert_paused_at(eng, CHECKPOINT_FLOW_SHIP_SIGNOFF)

    def test_sign_ship_refused_off_gate(self):
        eng = self.engine(self.base_canned())
        self.assertEqual(eng.run(), EXIT_PAUSED)  # mission_start
        with self.assertRaises(FlowHardFail) as ctx:
            flow_qa.sign_ship(eng, signer="human")
        self.assertIn("--sign-ship refused", ctx.exception.reason)
        self.assertIn("mission_start", ctx.exception.reason)

    def test_ship_gate_regenerates_identically_from_unchanged_state(self):
        eng = self.drive_to_ship_gate()
        with open(self.results_path(), "rb") as fh:
            first = fh.read()
        # Force a re-entry of the ship handler (a fresh pause instance).
        eng.state.halt = None
        eng.state.state = STATE_SHIP_SIGNOFF_PENDING
        eng._save_state()
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        with open(self.results_path(), "rb") as fh:
            second = fh.read()
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
