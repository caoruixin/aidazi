"""Cluster A tests — flow.cli: the exit-code contract (0/1/2/10/11),
fail-closed charter gating (non-flow / unknown / validator-rejected charters
⇒ INVALID=2), mock adapter wiring via build_flow_adapters, --decision routing,
and the --sign-plan/--sign-ship owning-cluster refusals. In-process cli.main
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
for _p in (_ENGINE_KIT_DIR, _TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import yaml  # noqa: E402
from adapters import AdapterError, MockAdapter  # noqa: E402

from flow import cli  # noqa: E402
from flow.cli import build_flow_adapters, default_flow_id  # noqa: E402
from flow.engine import (  # noqa: E402
    EXIT_ENDED, EXIT_ERROR, EXIT_INVALID, EXIT_PAUSED)
from flow.state import STATE_PLAN_PENDING  # noqa: E402
from _flow_test_support import (  # noqa: E402
    make_git_repo,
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

    def test_sign_ship_routes_to_cluster_d_error(self):
        ch = self.charter_file()
        rc, out = _main(["--charter", ch, "--repo-dir", self.repo,
                         "--sign-ship"])
        self.assertEqual(rc, EXIT_INVALID)
        self.assertIn("Cluster D", out)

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


if __name__ == "__main__":
    unittest.main()
