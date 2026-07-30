#!/usr/bin/env python3
"""Flow-orchestration G1: the run_loop flow-charter rejection guard (PLAN §2
decision 1 — the ONE sanctioned legacy-engine edit).

Offline + deterministic (stdlib unittest; mock adapters; temp dirs). Proves:
  * a flow charter (orchestration_mode: flow) is rejected at ALL THREE public
    execution entrypoints — run_loop / run_campaign_entry / run_requirement_entry
    — INCLUDING the injected-adapter/mock path (no validator runs there);
  * the CLI dispatch (main) maps the rejection to the clean exit code 2;
  * a legacy charter is UNAFFECTED at each entrypoint (golden: the mock dry-run
    still advances; campaign/requirement entries proceed PAST the guard to their
    pre-existing refusals; the whole pre-existing scheduling suite is the
    broader behavioral golden).
"""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SCHED_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_SCHED_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
for _p in (_SCHED_DIR, _ENGINE_KIT_DIR,
           os.path.join(_ENGINE_KIT_DIR, "audit"),
           os.path.join(_ENGINE_KIT_DIR, "orchestrator")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from driver import load_charter  # noqa: E402
import run_loop as rl  # noqa: E402

_LEGACY_CHARTER_PATH = os.path.join(
    _ENGINE_KIT_DIR, "orchestrator", "examples", "p2-charter.yaml")
_FLOW_TEMPLATE_PATH = os.path.join(
    _REPO_ROOT, "templates", "flow", "mission-charter.flow.yaml")


def _clock():
    seq = {"n": 0}

    def _now():
        seq["n"] += 1
        return f"2026-07-30T00:{seq['n']:02d}:00Z"

    return _now


def _flow_charter() -> dict:
    return load_charter(_FLOW_TEMPLATE_PATH)


def _unknown_mode_charter() -> dict:
    charter = load_charter(_LEGACY_CHARTER_PATH)
    charter["orchestration_mode"] = "hybrid"
    return charter


class RunLoopEntryGuardTests(unittest.TestCase):
    def test_run_loop_rejects_flow_charter_on_mock_path(self):
        # NO allow_real, NO validator — the guard alone must refuse before any
        # adapter (mock included) is built.
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(rl.CharterValidationError) as ctx:
                rl.run_loop(_flow_charter(), run_dir=d, loop_id="flow-guard-1",
                            subsprint_id="sprint-001", clock=_clock())
            self.assertIn("orchestration_mode: flow", str(ctx.exception))
            # Nothing ran: no artifacts were created in the run dir.
            self.assertEqual(os.listdir(d), [])

    def test_run_loop_rejects_flow_charter_with_injected_adapters(self):
        # The injected-adapter path (tests/mocks) is covered too (R2 P1-4).
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(rl.CharterValidationError):
                rl.run_loop(_flow_charter(), run_dir=d, loop_id="flow-guard-2",
                            subsprint_id="sprint-001", clock=_clock(),
                            adapters={"dev": object()})

    def test_legacy_mock_dry_run_still_advances(self):
        # GOLDEN: the legacy charter drives the unchanged clean dry-run.
        charter = load_charter(_LEGACY_CHARTER_PATH)
        with tempfile.TemporaryDirectory() as d:
            info = rl.run_loop(charter, run_dir=d, loop_id="flow-guard-3",
                               subsprint_id="sprint-001", clock=_clock())
            self.assertEqual(info["final_state"], "advance")
            self.assertTrue(info["ok"])

    def test_unknown_mode_rejected_on_mock_path(self):
        # Codex G1-R1 P2-a fold: an UNKNOWN orchestration_mode must not slip
        # through the never-validated mock/injected-adapter path either — the
        # guard rejects everything but absent/'delivery'.
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(rl.CharterValidationError) as ctx:
                rl.run_loop(_unknown_mode_charter(), run_dir=d,
                            loop_id="flow-guard-4", subsprint_id="sprint-001",
                            clock=_clock(), adapters={"dev": object()})
            self.assertIn("orchestration_mode: hybrid", str(ctx.exception))

    def test_explicit_delivery_mode_passes_the_guard(self):
        charter = load_charter(_LEGACY_CHARTER_PATH)
        charter["orchestration_mode"] = "delivery"
        with tempfile.TemporaryDirectory() as d:
            info = rl.run_loop(charter, run_dir=d, loop_id="flow-guard-5",
                               subsprint_id="sprint-001", clock=_clock())
            self.assertEqual(info["final_state"], "advance")


class CampaignEntryGuardTests(unittest.TestCase):
    def test_campaign_entry_rejects_flow_charter(self):
        result = rl.run_campaign_entry({}, _flow_charter(), clock=_clock())
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["exit_code"], rl.CAMPAIGN_EXIT_INVALID)
        self.assertIn("orchestration_mode: flow", result["error"])
        # Refused BEFORE the campaign home was even computed.
        self.assertNotIn("campaign_home", result)

    def test_campaign_entry_rejects_flow_charter_with_injected_adapters(self):
        result = rl.run_campaign_entry({}, _flow_charter(), clock=_clock(),
                                       adapters={"dev": object()})
        self.assertEqual(result["exit_code"], rl.CAMPAIGN_EXIT_INVALID)
        self.assertIn("orchestration_mode: flow", result["error"])

    def test_campaign_entry_rejects_unknown_mode(self):
        # Codex G1-R1 P2-a fold.
        result = rl.run_campaign_entry({}, _unknown_mode_charter(),
                                       clock=_clock(),
                                       adapters={"dev": object()})
        self.assertEqual(result["exit_code"], rl.CAMPAIGN_EXIT_INVALID)
        self.assertIn("orchestration_mode: hybrid", result["error"])

    def test_legacy_charter_passes_the_guard(self):
        # GOLDEN: a legacy charter with a bad plan proceeds PAST the guard into
        # the pre-existing fail-closed plan validation (its result carries the
        # campaign base keys and a NON-flow error). The full pre-existing
        # campaign suite (test_run_loop_campaign.py) is the broader golden.
        charter = load_charter(_LEGACY_CHARTER_PATH)
        with tempfile.TemporaryDirectory() as d:
            result = rl.run_campaign_entry(
                {}, charter, clock=_clock(), campaign_run_dir=d,
                adapters={"dev": object()})
            self.assertEqual(result["exit_code"], rl.CAMPAIGN_EXIT_INVALID)
            self.assertIn("campaign_home", result)  # got past the flow guard
            self.assertNotIn("orchestration_mode", result.get("error", ""))


class RequirementEntryGuardTests(unittest.TestCase):
    def test_requirement_entry_rejects_flow_charter(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = rl.run_requirement_entry(
                _flow_charter(), requirement_path="does-not-matter.md",
                charter_path=_FLOW_TEMPLATE_PATH, repo_dir=None,
                campaign_out=None)
        self.assertEqual(rc, rl.CAMPAIGN_EXIT_INVALID)
        self.assertIn("orchestration_mode: flow", buf.getvalue())

    def test_legacy_charter_passes_the_guard(self):
        # GOLDEN: the legacy charter reaches the pre-existing --repo-dir
        # refusal (the guard did not fire).
        charter = load_charter(_LEGACY_CHARTER_PATH)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = rl.run_requirement_entry(
                charter, requirement_path="does-not-matter.md",
                charter_path=_LEGACY_CHARTER_PATH, repo_dir=None,
                campaign_out=None)
        self.assertEqual(rc, rl.CAMPAIGN_EXIT_INVALID)
        out = buf.getvalue()
        self.assertIn("--repo-dir is REQUIRED", out)
        self.assertNotIn("orchestration_mode", out)


class CliDispatchGuardTests(unittest.TestCase):
    def test_cli_single_loop_flow_charter_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rl.main(["--charter", _FLOW_TEMPLATE_PATH,
                              "--run-dir", os.path.join(d, "run"),
                              "--loop-id", "flow-cli-guard"])
            self.assertEqual(rc, 2)
            self.assertIn("orchestration_mode: flow", buf.getvalue())

    def test_cli_legacy_charter_matches_frozen_6d6e979_oracle(self):
        # Codex G1-R1 P0-4: CLI-level legacy golden. The fixture file holds the
        # exit code + the deterministic behavioral lines (state trace / final
        # state / spawn count) captured by running THE 6d6e979 TREE's
        # run_loop.py main() over the same legacy charter. Never regenerate it
        # from a newer tree — it is the frozen oracle.
        golden = os.path.join(
            _ENGINE_KIT_DIR, "validators", "tests", "fixtures",
            "legacy_golden", "run_loop_cli.lines.txt")
        with open(golden, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        expected_exit = int(lines[0].split(":", 1)[1])
        expected_behavior = lines[1:]
        with tempfile.TemporaryDirectory() as d:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rl.main(["--charter", _LEGACY_CHARTER_PATH,
                              "--run-dir", os.path.join(d, "run"),
                              "--loop-id", "legacy-cli-golden"])
        self.assertEqual(rc, expected_exit)
        got = [l for l in buf.getvalue().splitlines()
               if l.startswith(("state trace", "final state", "spawn count"))]
        self.assertEqual(got, expected_behavior)


if __name__ == "__main__":
    unittest.main()
