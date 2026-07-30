"""Cluster A/D tests — flow.cli: the exit-code contract (0/1/2/10/11),
fail-closed charter gating (non-flow / unknown / validator-rejected charters
⇒ INVALID=2), mock adapter wiring via build_flow_adapters, --decision routing,
the --sign-plan refusals, the REAL --sign-ship surface (off-gate refusal +
live-binding authoring + rc0), and the full offline milestone: fresh start →
plan → sign → deliver → QA rounds → ship signoff rc10 → --sign-ship → done
rc0 with a green audit chain (the engine-complete proof). In-process cli.main
calls (no subprocess), template flow charter as the validator-clean fixture."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR,
           os.path.join(_ENGINE_KIT_DIR, "audit")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log  # noqa: E402
import yaml  # noqa: E402
from adapters import AdapterError, MockAdapter  # noqa: E402

from flow import cli  # noqa: E402
from flow import deliver as flow_deliver  # noqa: E402
from flow import plan_loop  # noqa: E402
from flow import qa_loop as flow_qa  # noqa: E402
from flow import signoff  # noqa: E402
from flow.cli import build_flow_adapters, default_flow_id  # noqa: E402
from flow.engine import (  # noqa: E402
    EXIT_DONE, EXIT_ENDED, EXIT_ERROR, EXIT_INVALID, EXIT_PAUSED, FlowEngine)
from flow.state import STATE_PLAN_PENDING  # noqa: E402
from _flow_test_support import (  # noqa: E402
    FakeClock,
    acting_qa,
    committing_deliver,
    committing_triage,
    disposition,
    git,
    make_git_repo,
    plan_verdict,
    qa_finding,
    qa_verdict,
    review_verdict,
    write_decision,
    write_requirement,
)

TEMPLATE_CHARTER = os.path.join(_REPO_ROOT, "templates", "flow",
                                "mission-charter.flow.yaml")

FIXED_NOW = "2026-07-30T01:02:03Z"


def _now() -> str:
    return FIXED_NOW


def _main(argv) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.main(argv, now=_now)
    return rc, buf.getvalue()


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.requirement = write_requirement(self.tmp)

    def charter_file(self, mutate=None) -> str:
        with open(TEMPLATE_CHARTER, "r", encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)
        if mutate is not None:
            mutate(charter)
        path = os.path.join(self.tmp, "charter.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(charter, fh, sort_keys=False)
        return path

    def run_dir(self, flow_id: str) -> str:
        return os.path.join(self.repo, ".orchestrator", "flow", flow_id)

    def state_json(self, flow_id: str) -> dict:
        with open(os.path.join(self.run_dir(flow_id), "state.json"),
                  encoding="utf-8") as fh:
            return json.load(fh)


class ExitCodeContractTests(CliTestBase):
    def test_fresh_start_pauses_at_mission_start_rc10(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--requirement", self.requirement,
                         "--flow-id", "cli-1"])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("mission_start", out)
        st = self.state_json("cli-1")
        self.assertEqual(st["state"], "halted")
        self.assertEqual(st["halt"]["checkpoint_id"], "mission_start")
        self.assertEqual(st["spawn_count"], 0)

    def test_decision_abort_routes_and_ends_rc11(self):
        ch = self.charter_file()
        rc, _ = _main(["--charter", ch, "--repo-dir", self.repo,
                       "--requirement", self.requirement,
                       "--flow-id", "cli-2"])
        self.assertEqual(rc, EXIT_PAUSED)
        halt = self.state_json("cli-2")["halt"]
        dp = os.path.join(self.tmp, "abort.json")
        write_decision(dp, "cli-2", halt, "abort")
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--flow-id", "cli-2", "--decision", dp])
        self.assertEqual(rc, EXIT_ENDED)
        self.assertIn("ENDED", out)
        self.assertEqual(self.state_json("cli-2")["halt"]["halt_resume_state"],
                         "")

    def test_decision_proceed_dispatches_plan_spawn_fail_closed(self):
        # Cluster B wires the REAL plan_pending handler into the CLI path: a
        # proceed now dispatches the first plan spawn. With no canned mock
        # response the adapter fails ⇒ deliver_gate_hard_fail checkpoint (the
        # spawn hard-fault route, flow-loop.md §4.3 #6) — a recorded human
        # pause (rc10), never a silent pass.
        ch = self.charter_file()
        _main(["--charter", ch, "--repo-dir", self.repo,
               "--requirement", self.requirement, "--flow-id", "cli-3"])
        halt = self.state_json("cli-3")["halt"]
        dp = os.path.join(self.tmp, "proceed.json")
        write_decision(dp, "cli-3", halt, "proceed")
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--flow-id", "cli-3", "--decision", dp])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertIn("deliver_gate_hard_fail", out)
        st = self.state_json("cli-3")
        self.assertEqual(st["state"], "halted")
        self.assertEqual(st["halt"]["checkpoint_id"], "deliver_gate_hard_fail")
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_PLAN_PENDING)
        self.assertEqual(st["spawn_count"], 1)  # the plan spawn WAS dispatched
        # the decision WAS ingested + applied before the spawn was reached
        self.assertEqual(st["decision_journal"][0]["phase"], "consumed")

    def test_resume_while_paused_is_rc10_again(self):
        ch = self.charter_file()
        _main(["--charter", ch, "--repo-dir", self.repo,
               "--requirement", self.requirement, "--flow-id", "cli-4"])
        rc, _ = _main(["--charter", ch, "--repo-dir", self.repo,
                       "--flow-id", "cli-4", "--resume"])
        self.assertEqual(rc, EXIT_PAUSED)


class InvalidInputTests(CliTestBase):
    def test_charter_without_orchestration_mode_rejected(self):
        def strip_mode(c):
            del c["orchestration_mode"]
        ch = self.charter_file(strip_mode)
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("orchestration_mode", out)

    def test_unknown_orchestration_mode_rejected(self):
        def bad_mode(c):
            c["orchestration_mode"] = "hybrid"
        ch = self.charter_file(bad_mode)
        rc, _ = _main(["--charter", ch, "--repo-dir", self.repo,
                       "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)

    def test_validator_rejected_flow_charter_is_invalid(self):
        def drop_allowlist(c):
            del c["tooling"]["qa"]["write_allowlist"]
        ch = self.charter_file(drop_allowlist)
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("failed validation", out)

    def test_missing_charter_file_rejected(self):
        rc, _ = _main(["--charter", os.path.join(self.tmp, "nope.yaml"),
                       "--repo-dir", self.repo,
                       "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)

    def test_sign_plan_without_flow_id_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("--flow-id", out)

    def test_sign_plan_on_missing_run_home_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan", "--flow-id", "no-such-flow"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("REFUSED", out)

    def test_sign_plan_cannot_combine_with_resume_or_requirement(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan", "--flow-id", "cli-s", "--resume"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("discrete signing act", out)
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan", "--flow-id", "cli-s",
                         "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("discrete signing act", out)

    def test_sign_plan_refused_at_mission_start_pause(self):
        ch = self.charter_file()
        _main(["--charter", ch, "--repo-dir", self.repo,
               "--requirement", self.requirement, "--flow-id", "cli-sp"])
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan", "--flow-id", "cli-sp"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("REFUSED", out)
        self.assertIn("plan_signoff", out)

    def test_sign_ship_without_flow_id_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-ship"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("--flow-id", out)

    def test_sign_ship_cannot_combine_with_resume_or_requirement(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-ship", "--flow-id", "cli-ss", "--resume"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("discrete signing act", out)
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-ship", "--flow-id", "cli-ss",
                         "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("discrete signing act", out)

    def test_sign_ship_refused_off_gate(self):
        ch = self.charter_file()
        _main(["--charter", ch, "--repo-dir", self.repo,
               "--requirement", self.requirement, "--flow-id", "cli-og"])
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-ship", "--flow-id", "cli-og"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("REFUSED", out)
        self.assertIn("flow_ship_signoff", out)

    def test_sign_plan_and_sign_ship_cannot_combine(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-plan", "--sign-ship", "--flow-id", "cli-2s"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("one per invocation", out)

    def test_fresh_start_without_requirement_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("--requirement", out)

    def test_resume_with_requirement_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--requirement", self.requirement,
                         "--flow-id", "cli-x", "--resume"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("FRESH-start", out)

    def test_resume_without_flow_id_or_run_dir_rejected(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo, "--resume"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("--flow-id", out)


class FlowIdDerivationTests(CliTestBase):
    def test_default_flow_id_is_slug_plus_injected_timestamp(self):
        with open(TEMPLATE_CHARTER, "r", encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)
        fid = default_flow_id(charter, _now)
        self.assertEqual(fid, "flow-example-001-20260730-010203")

    def test_fresh_start_without_flow_id_uses_the_derived_default(self):
        ch = self.charter_file()
        rc, _ = _main(["--charter", ch, "--repo-dir", self.repo,
                       "--requirement", self.requirement])
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertTrue(os.path.isfile(os.path.join(
            self.run_dir("flow-example-001-20260730-010203"), "state.json")))


class BuildFlowAdaptersTests(CliTestBase):
    def _charter(self) -> dict:
        with open(TEMPLATE_CHARTER, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)

    def test_mock_default_wires_all_four_roles_with_charter_routing(self):
        adapters = build_flow_adapters(self._charter())
        self.assertEqual(sorted(adapters), ["deliver", "plan", "plan_review",
                                            "qa"])
        for role, a in adapters.items():
            self.assertIsInstance(a, MockAdapter)
        self.assertEqual(adapters["plan"].harness, "claude_code")
        self.assertEqual(adapters["plan_review"].harness, "codex")
        self.assertEqual(adapters["qa"].model, "gpt-5.6-terra")

    def test_mock_without_canned_table_fails_closed(self):
        adapters = build_flow_adapters(self._charter())
        with self.assertRaises(AdapterError):
            adapters["plan"].spawn("plan", "p", [], {})

    def test_canned_table_is_keyed_role_call_index_for_multi_round(self):
        canned = {
            ("plan", 0): {"round": 1},
            ("plan", 1): {"round": 2},
            ("plan",): {"round": 99},          # fallback for later calls
            ("triage", 0): {"triaged": True},  # triage rides deliver's adapter
        }
        adapters = build_flow_adapters(self._charter(), canned=canned)
        plan = adapters["plan"]
        self.assertEqual(plan.spawn("plan", "p", [], {}), {"round": 1})
        self.assertEqual(plan.spawn("plan", "p", [], {}), {"round": 2})
        self.assertEqual(plan.spawn("plan", "p", [], {}), {"round": 99})
        deliver = adapters["deliver"]
        self.assertEqual(deliver.spawn("triage", "p", [], {}),
                         {"triaged": True})

    def test_allow_real_resolves_registry_classes_without_io(self):
        adapters = build_flow_adapters(self._charter(), allow_real=True)
        self.assertEqual(adapters["plan"].harness, "claude_code")
        self.assertEqual(adapters["plan_review"].harness, "codex")
        self.assertEqual(adapters["deliver"].harness, "claude_code")
        self.assertEqual(adapters["qa"].harness, "codex")
        self.assertEqual(adapters["qa"].model, "gpt-5.6-terra")

    def test_allow_real_rejects_malformed_timeout(self):
        charter = self._charter()
        charter["tooling"]["plan"]["timeout_seconds"] = "1800"
        with self.assertRaises(ValueError):
            build_flow_adapters(charter, allow_real=True)


class OfflineMilestoneTests(CliTestBase):
    """The engine-complete proof (PLAN §6 cluster D test list): the WHOLE
    10-state machine offline — fresh start → mission_start → plan →
    plan-review PASS → HUMAN plan sign → deliver (scope 闸 + eval 门) → QA
    round 1 (P0) → triage accept+fix → QA round 2 clean → flow_ship_signoff
    rc10 → CLI --sign-ship → done rc0, audit chain green. The run home sits
    at the CLI DEFAULT location inside the repo (gitignored, the adopter
    posture); the drive up to the ship gate is engine-level with canned
    adapters, the ship signature goes through the REAL CLI."""

    FLOW = "cli-ship-1"

    def test_full_offline_milestone_to_ship_rc0(self):
        # Adopter posture: the in-repo run home is git-invisible.
        with open(os.path.join(self.repo, ".gitignore"), "w",
                  encoding="utf-8") as fh:
            fh.write(".orchestrator/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "chore: ignore the run home")

        def mutate(c):
            c["tooling"]["eval"]["cmd"] = 'cd "$EVAL_REPO_DIR" && true'
            c["budget"]["max_wall_clock_minutes"] = 10 ** 6
        ch_path = self.charter_file(mutate)
        with open(ch_path, "r", encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)

        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(1, []),
            ("deliver", 0): committing_deliver(
                self.repo, {"feature.txt": "delivered\n"}),
            ("qa", 0): qa_verdict(
                1, [qa_finding("F1", "P0", evidence=("feature.txt:1",))]),
            ("triage", 0): committing_triage(
                self.repo, 1, [disposition("F1")],
                files={"feature_fix.txt": "fixed\n"}),
            ("qa", 1): qa_verdict(2, []),
        }
        adapters = {role: MockAdapter(dict(canned), harness="mock")
                    for role in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(charter, self.repo, adapters=adapters,
                         flow_id=self.FLOW, clock=FakeClock(),
                         requirement_path=self.requirement)
        plan_loop.wire(eng)
        flow_deliver.wire(eng)
        flow_qa.wire(eng)

        # idle → mission_start (rc10) → proceed → plan ↔ review → plan
        # signoff (rc10) → HUMAN sign → deliver → QA loop → ship gate (rc10).
        self.assertEqual(eng.run(), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "mission_start")
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, self.FLOW, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        signoff.sign_plan(eng, signer="human")
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "flow_ship_signoff")

        # The HUMAN ships through the REAL CLI (same charter file, same run
        # home): authored from live state, five bindings, ingested → rc0.
        rc, out = _main(["--charter", ch_path, "--repo-dir", self.repo,
                         "--flow-id", self.FLOW, "--sign-ship",
                         "--signer", "human"])
        self.assertEqual(rc, EXIT_DONE)
        self.assertIn("ship decision authored by 'human'", out)
        self.assertIn("DONE — shipped.", out)

        st = self.state_json(self.FLOW)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["qa_round"], 2)
        self.assertEqual(st["decision_journal"][-1]["decision"]["action"]
                         ["kind"], "ship")
        self.assertEqual(st["decision_journal"][-1]["phase"], "consumed")

        # RESULTS.md sidecar + audit chain green end-to-end.
        results = os.path.join(self.repo, "docs", "plans", self.FLOW,
                               "RESULTS.md")
        self.assertTrue(os.path.isfile(results))
        ledger = os.path.join(self.run_dir(self.FLOW), "audit",
                              f"flow-{self.FLOW}.jsonl")
        self.assertTrue(audit_log.verify_chain(ledger).ok)
        types = [e["type"] for e in audit_log.read_events(ledger)]
        for expected in ("flow_start", "plan_signed", "plan_audit_commit",
                         "deliver_complete", "qa_round", "triage_round",
                         "flow_ship_signoff_gate", "decision_validated",
                         "flow_shipped", "decision_consumed"):
            self.assertIn(expected, types)

    FLOW2 = "cli-ship-2"

    def test_full_offline_milestone_with_violation_and_escalation(self):
        """Cluster G3+E dry-run coverage completion: the SAME offline
        milestone shape, but the road to ship passes through ONE violation
        path (QA writes a do_not_touch file ⇒ qa_allowlist_violation
        quarantine ⇒ human revert_and_resume) and ONE escalation path (triage
        rejects, QA re-raises ⇒ contested ⇒ qa_triage_deadlock ⇒ human
        arbitrates fix_required) — plus both human gates. Everything offline,
        canned adapters; the ship signature goes through the REAL CLI."""
        with open(os.path.join(self.repo, ".gitignore"), "w",
                  encoding="utf-8") as fh:
            fh.write(".orchestrator/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "chore: ignore the run home")

        def mutate(c):
            c["tooling"]["eval"]["cmd"] = 'cd "$EVAL_REPO_DIR" && true'
            c["budget"]["max_wall_clock_minutes"] = 10 ** 6
        ch_path = self.charter_file(mutate)
        with open(ch_path, "r", encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)

        p0 = qa_finding("F1", "P0", evidence=("feature.txt:1",))
        canned = {
            ("plan", 0): plan_verdict(1),
            ("plan_review", 0): review_verdict(1, []),
            ("deliver", 0): committing_deliver(
                self.repo, {"feature.txt": "delivered\n"}),
            # VIOLATION: QA reports the P0 but also tampers with src/** (the
            # charter do_not_touch) — the whole verdict is quarantined.
            ("qa", 0): acting_qa(
                self.repo, qa_verdict(1, [p0]),
                files={"src/app.py": "print('tampered')\n"}),
            # After the human revert, round 1 re-runs CLEANLY with the P0.
            ("qa", 1): qa_verdict(1, [p0]),
            # ESCALATION: triage REJECTS F1 …
            ("triage", 0): committing_triage(
                self.repo, 1,
                [disposition("F1", "rejected",
                             rationale="works as designed per PLAN §3")]),
            # … QA round 2 re-raises it (⇒ contested ⇒ deadlock) …
            ("qa", 2): qa_verdict(2, [p0]),
            # … the human arbitrates fix_required; triage round fixes it.
            ("triage", 1): committing_triage(
                self.repo, 2, [disposition("F1")],
                files={"feature_fix.txt": "fixed after arbitration\n"}),
            ("qa", 3): qa_verdict(3, []),
        }
        adapters = {role: MockAdapter(dict(canned), harness="mock")
                    for role in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(charter, self.repo, adapters=adapters,
                         flow_id=self.FLOW2, clock=FakeClock(),
                         requirement_path=self.requirement)
        plan_loop.wire(eng)
        flow_deliver.wire(eng)
        flow_qa.wire(eng)

        # Gate 0 + gate 1 (human): mission_start → plan → plan signoff.
        self.assertEqual(eng.run(), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "mission_start")
        dp = os.path.join(self.tmp, "d2-proceed.json")
        write_decision(dp, self.FLOW2, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"], "plan_signoff")
        signoff.sign_plan(eng, signer="human")

        # VIOLATION path: deliver → QA violates → quarantine (rc10).
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "qa_allowlist_violation")
        self.assertIn("quarantined_verdict", eng.state.qa_loop)
        dp = os.path.join(self.tmp, "d2-revert.json")
        write_decision(dp, self.FLOW2, eng.state.halt, "revert_and_resume",
                       action_fields={"target_fingerprint":
                                      eng.state.qa_round_baseline.to_dict()})
        eng.ingest_decision(dp)
        with open(os.path.join(self.repo, "src", "app.py"),
                  encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "print('v1')\n")  # really reverted

        # ESCALATION path: clean round 1 (P0) → reject → re-raise → deadlock.
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "qa_triage_deadlock")
        dp = os.path.join(self.tmp, "d2-arb.json")
        write_decision(dp, self.FLOW2, eng.state.halt, "arbitrate",
                       action_fields={"resolutions": [
                           {"finding_id": "F1",
                            "resolution": "fix_required",
                            "rationale": "the defect is real; fix it"}]})
        eng.ingest_decision(dp)

        # Fix round → clean round 3 → gate 2 (human) through the REAL CLI.
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng.state.halt["checkpoint_id"],
                         "flow_ship_signoff")
        rc, out = _main(["--charter", ch_path, "--repo-dir", self.repo,
                         "--flow-id", self.FLOW2, "--sign-ship",
                         "--signer", "human"])
        self.assertEqual(rc, EXIT_DONE)
        self.assertIn("DONE — shipped.", out)

        st = self.state_json(self.FLOW2)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["qa_round"], 3)
        # The whole story is on the hash-chained audit spine.
        ledger = os.path.join(self.run_dir(self.FLOW2), "audit",
                              f"flow-{self.FLOW2}.jsonl")
        self.assertTrue(audit_log.verify_chain(ledger).ok)
        types = [e["type"] for e in audit_log.read_events(ledger)]
        for expected in ("qa_allowlist_violation", "revert_executed",
                         "qa_triage_deadlock", "plan_signed",
                         "flow_shipped"):
            self.assertIn(expected, types)


if __name__ == "__main__":
    unittest.main()
