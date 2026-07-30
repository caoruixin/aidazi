"""Cluster A tests — flow.state: FlowState round-trip against the REAL
flow-state.schema.json contract, atomic persistence, both-ways resume guards,
workspace fingerprints on a real temp git repo, and the DecisionJournal +
effect-journal shapes. Hermetic (stdlib unittest, temp dirs, no adapters)."""

import json
import os
import subprocess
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

from jsonschema import Draft202012Validator  # noqa: E402

from flow.state import (  # noqa: E402
    DETACHED,
    EFFECT_DONE,
    EFFECT_INTENT,
    PHASE_VALIDATED,
    STATE_DELIVER_PENDING,
    STATE_HALTED,
    DecisionJournalEntry,
    EffectJournalEntry,
    FlowHardFail,
    FlowState,
    InFlightOp,
    WorkspaceFingerprint,
    load_state,
    save_state,
    workspace_fingerprint,
)
from _flow_test_support import git, make_git_repo  # noqa: E402

_SCHEMA_PATH = os.path.join(_REPO_ROOT, "schemas", "flow",
                            "flow-state.schema.json")
with open(_SCHEMA_PATH, "r", encoding="utf-8") as _fh:
    FLOW_STATE_SCHEMA = json.load(_fh)
STATE_VALIDATOR = Draft202012Validator(FLOW_STATE_SCHEMA)


def _schema_errors(instance) -> list:
    return [f"{'.'.join(str(p) for p in e.absolute_path)}: {e.message}"
            for e in STATE_VALIDATOR.iter_errors(instance)]


def _fp(**over) -> WorkspaceFingerprint:
    base = dict(
        head_oid="a" * 40,
        symbolic_ref="refs/heads/main",
        index_hash="b" * 64,
        tracked_hash="c" * 64,
        untracked_hash="d" * 64,
    )
    base.update(over)
    return WorkspaceFingerprint(**base)


def _decision(kind="proceed", checkpoint_id="mission_start") -> dict:
    action = {"kind": kind}
    if kind == "abort":
        action["rationale"] = "why"
    return {
        "schema": "flow-checkpoint-decision@1",
        "flow_id": "flow-rt-1",
        "checkpoint_id": checkpoint_id,
        "checkpoint_digest": "e" * 64,
        "decision_digest": "f" * 64,
        "action": action,
        "signer": "tester",
        "signed_at": "2026-07-30T00:00:00Z",
    }


def _minimal_state(**over) -> FlowState:
    kw = dict(
        flow_id="flow-rt-1",
        requirement_snapshot={"path": "requirement.snapshot.md",
                              "sha256": "1" * 64},
        charter_hash="2" * 64,
    )
    kw.update(over)
    return FlowState(**kw)


def _maximal_state() -> FlowState:
    effect_done = EffectJournalEntry(
        idempotency_key="k1", action_kind="revert_and_resume",
        payload={"kind": "revert_and_resume",
                 "target_fingerprint": _fp().to_dict()},
        pre_fingerprint=_fp(), status=EFFECT_DONE, post_fingerprint=_fp())
    effect_intent = EffectJournalEntry(
        idempotency_key="k2", action_kind="revert_and_resume",
        payload={"kind": "revert_and_resume",
                 "target_fingerprint": _fp().to_dict()},
        pre_fingerprint=_fp(), status=EFFECT_INTENT)
    entry = DecisionJournalEntry(
        decision_digest="f" * 64,
        checkpoint_id="inflight_recovery",
        checkpoint_digest="e" * 64,
        phase=PHASE_VALIDATED,
        decision=_decision("revert_and_resume", "inflight_recovery"),
    )
    entry.decision["action"]["target_fingerprint"] = _fp().to_dict()
    entry.effect_journal = [effect_done, effect_intent]
    return _minimal_state(
        state=STATE_DELIVER_PENDING,
        plan_round=3,
        qa_round=1,
        spawn_count=7,
        eval_retry_used=True,
        plan_doc={"path": "docs/plans/flow-rt-1/PLAN.md", "sha256": "3" * 64,
                  "version": 2},
        skill_grant={"requested": ["writing-plans", "made-up"],
                     "accepted": ["writing-plans"],
                     "rejected": [{"id": "made-up",
                                   "reason": "not in the closed catalog"}]},
        plan_loop={"rounds_since_new_finding": 1,
                   "reviews_committed": 3,
                   "window_baseline_round": 0,
                   "window_budget": 8,
                   "re_scope_guidance": "cut the exporter",
                   "last_review_verdict": {
                       "path": "audit/transcripts/0004__plan_review__output.json",
                       "sha256": "5" * 64}},
        pre_deliver_baseline=_fp(),
        qa_round_baseline=_fp(head_oid="9" * 40),
        signoff_ref="signoff/plan-signoff.json",
        in_flight_op=InFlightOp(
            attempt_id="flow-rt-1-a0007", role="deliver",
            pre_spawn_fingerprint=_fp(), started_at="2026-07-30T00:00:05Z"),
        decision_journal=[entry],
        # Cluster C: the engine-initiated effect journal (PLAN audit commit).
        engine_effects=[EffectJournalEntry(
            idempotency_key="plan_audit_commit:flow-rt-1:v2:" + "3" * 16,
            action_kind="plan_audit_commit",
            payload={"paths": ["docs/plans/flow-rt-1/PLAN.md"],
                     "plan_sha256": "3" * 64, "version": 2,
                     "parent": "a" * 40},
            pre_fingerprint=_fp(), status=EFFECT_DONE,
            post_fingerprint=_fp())],
        halt={"checkpoint_id": "inflight_recovery",
              "checkpoint_digest": "e" * 64,
              "checkpoint_path": "checkpoints/x.md",
              "reason": "r",
              "halt_resume_state": STATE_DELIVER_PENDING},
        budget={"wall_clock_started_at": "2026-07-30T00:00:01Z",
                "usd_spent": 0.0, "fix_rounds_used": 0},
        audit_chain_head="4" * 64,
        updated_at="2026-07-30T00:00:10Z",
    )


class FlowStateRoundTripTests(unittest.TestCase):
    def test_minimal_state_validates_and_round_trips(self):
        st = _minimal_state(updated_at="2026-07-30T00:00:01Z")
        d = st.to_dict()
        self.assertEqual(_schema_errors(d), [])
        again = FlowState.from_dict(d)
        self.assertEqual(again.to_dict(), d)

    def test_maximal_state_validates_and_round_trips(self):
        st = _maximal_state()
        d = st.to_dict()
        self.assertEqual(_schema_errors(d), [])
        again = FlowState.from_dict(d)
        self.assertEqual(again.to_dict(), d)

    def test_optional_fields_are_conditionally_emitted(self):
        d = _minimal_state(updated_at="t").to_dict()
        for absent in ("eval_retry_used", "plan_doc", "skill_grant",
                       "plan_loop", "pre_deliver_baseline",
                       "qa_round_baseline", "signoff_ref", "in_flight_op",
                       "halt", "budget", "audit_chain_head"):
            self.assertNotIn(absent, d)

    def test_journal_and_effect_shapes_round_trip(self):
        st = _maximal_state()
        d = st.to_dict()
        entry = d["decision_journal"][0]
        self.assertEqual(entry["phase"], PHASE_VALIDATED)
        effects = entry["effect_journal"]
        self.assertEqual(effects[0]["status"], EFFECT_DONE)
        self.assertIn("post_fingerprint", effects[0])
        self.assertEqual(effects[1]["status"], EFFECT_INTENT)
        self.assertNotIn("post_fingerprint", effects[1])  # conditional emit
        rebuilt = FlowState.from_dict(d)
        self.assertIsNone(
            rebuilt.decision_journal[0].effect_journal[1].post_fingerprint)
        self.assertEqual(rebuilt.to_dict(), d)

    def test_done_effect_without_post_fingerprint_is_schema_rejected(self):
        # The dataclass CAN express the corrupt shape; the schema (the G1
        # contract) must reject it — a done effect without its verified post
        # state is a corrupt journal, never reconciled around.
        st = _maximal_state()
        d = st.to_dict()
        del d["decision_journal"][0]["effect_journal"][0]["post_fingerprint"]
        self.assertTrue(_schema_errors(d))

    def test_fingerprint_requires_all_five_components(self):
        d = _maximal_state().to_dict()
        del d["pre_deliver_baseline"]["untracked_hash"]
        self.assertTrue(_schema_errors(d))


class BothWaysGuardTests(unittest.TestCase):
    def test_from_dict_rejects_wrong_schema_const(self):
        d = _minimal_state(updated_at="t").to_dict()
        d["schema"] = "run-state@1"
        with self.assertRaises(FlowHardFail):
            FlowState.from_dict(d)

    def test_from_dict_rejects_non_flow_mode(self):
        d = _minimal_state(updated_at="t").to_dict()
        d["orchestration_mode"] = "delivery"
        with self.assertRaises(FlowHardFail):
            FlowState.from_dict(d)

    def test_from_dict_rejects_legacy_runstate_shape(self):
        # The legacy engine's state.json (RunState) has neither guard key.
        legacy = {"loop_id": "loop-1", "subsprint_id": "s-1",
                  "state": "dev_pending", "fix_round": 0, "spawn_count": 3}
        with self.assertRaises(FlowHardFail):
            FlowState.from_dict(legacy)

    def test_load_state_refuses_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FlowHardFail):
                load_state(os.path.join(tmp, "state.json"))


class AtomicSaveTests(unittest.TestCase):
    def test_save_then_load_round_trips_and_stamps_updated_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "run", "state.json")
            st = _minimal_state()
            save_state(st, path, now="2026-07-30T00:00:09Z")
            self.assertEqual(st.updated_at, "2026-07-30T00:00:09Z")
            loaded = load_state(path)
            self.assertEqual(loaded.to_dict(), st.to_dict())
            self.assertEqual(_schema_errors(loaded.to_dict()), [])

    def test_save_replaces_atomically_and_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            st = _minimal_state()
            save_state(st, path, now="t1")
            st.spawn_count = 5
            save_state(st, path, now="t2")
            self.assertEqual(load_state(path).spawn_count, 5)
            leftovers = [f for f in os.listdir(tmp) if f != "state.json"]
            self.assertEqual(leftovers, [])


class WorkspaceFingerprintTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = make_git_repo(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_components_match_repo_reality(self):
        fp = workspace_fingerprint(self.repo)
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.assertEqual(fp.head_oid, head)
        self.assertEqual(fp.symbolic_ref, "refs/heads/main")
        for comp in ("index_hash", "tracked_hash", "untracked_hash"):
            self.assertRegex(getattr(fp, comp), r"^[0-9a-f]{64}$")
        # Deterministic: recompute is identical on an untouched tree.
        self.assertEqual(workspace_fingerprint(self.repo).diff(fp), [])

    def test_detached_head_rejected_strict_and_marked_lenient(self):
        git(self.repo, "checkout", "-q", "--detach")
        with self.assertRaises(FlowHardFail):
            workspace_fingerprint(self.repo)
        fp = workspace_fingerprint(self.repo, allow_detached=True)
        self.assertEqual(fp.symbolic_ref, DETACHED)

    def test_same_oid_branch_switch_moves_only_symbolic_ref(self):
        base = workspace_fingerprint(self.repo)
        git(self.repo, "checkout", "-q", "-b", "twin")  # same OID, new ref
        after = workspace_fingerprint(self.repo)
        self.assertEqual(after.diff(base), ["symbolic_ref"])

    def test_tracked_modification_moves_tracked_hash(self):
        base = workspace_fingerprint(self.repo)
        with open(os.path.join(self.repo, "src", "app.py"), "w") as fh:
            fh.write("print('v2')\n")
        after = workspace_fingerprint(self.repo)
        self.assertIn("tracked_hash", after.diff(base))
        self.assertNotIn("head_oid", after.diff(base))

    def test_untracked_path_moves_untracked_hash(self):
        base = workspace_fingerprint(self.repo)
        with open(os.path.join(self.repo, "scratch.txt"), "w") as fh:
            fh.write("half-finished\n")
        after = workspace_fingerprint(self.repo)
        self.assertIn("untracked_hash", after.diff(base))

    def test_staged_change_moves_index_hash(self):
        base = workspace_fingerprint(self.repo)
        with open(os.path.join(self.repo, "staged.txt"), "w") as fh:
            fh.write("staged\n")
        git(self.repo, "add", "staged.txt")
        after = workspace_fingerprint(self.repo)
        self.assertIn("index_hash", after.diff(base))

    def test_commit_moves_head_oid(self):
        base = workspace_fingerprint(self.repo)
        with open(os.path.join(self.repo, "src", "app.py"), "a") as fh:
            fh.write("# more\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "change")
        after = workspace_fingerprint(self.repo)
        self.assertIn("head_oid", after.diff(base))
        self.assertEqual(after.symbolic_ref, "refs/heads/main")

    def test_untracked_content_change_detected_not_just_path(self):
        with open(os.path.join(self.repo, "scratch.txt"), "w") as fh:
            fh.write("A\n")
        base = workspace_fingerprint(self.repo)
        with open(os.path.join(self.repo, "scratch.txt"), "w") as fh:
            fh.write("B\n")
        after = workspace_fingerprint(self.repo)
        self.assertEqual(after.diff(base), ["untracked_hash"])

    def test_not_a_git_repo_fails_closed(self):
        with tempfile.TemporaryDirectory() as plain:
            with self.assertRaises(FlowHardFail):
                workspace_fingerprint(plain)

    def test_in_flight_op_round_trips_with_real_fingerprint(self):
        fp = workspace_fingerprint(self.repo)
        op = InFlightOp(attempt_id="flow-rt-1-a0001", role="deliver",
                        pre_spawn_fingerprint=fp,
                        started_at="2026-07-30T00:00:02Z")
        st = _minimal_state(in_flight_op=op, updated_at="t")
        d = st.to_dict()
        self.assertEqual(_schema_errors(d), [])
        self.assertEqual(FlowState.from_dict(d).to_dict(), d)


if __name__ == "__main__":
    unittest.main()
