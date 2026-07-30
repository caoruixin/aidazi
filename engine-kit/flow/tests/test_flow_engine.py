"""Cluster A tests — flow.engine chassis: fresh start + mission_start before
any spawn, three-phase decision ingestion (happy path + every fail-closed
rejection + phase-boundary crash reconciliation), effect-journal machinery
(synthetic executor; both crash sides), in-flight spawn reconciliation
(read-only / mutating identical / fingerprint drift / detach), the spawn
boundary (AdapterError + schema-invalid ⇒ gate_hard_fail, monotone seq across
crash), injected-clock budget halt, and audit-chain verification. Hermetic:
MockAdapter only, temp git repos, injected clock."""

import hashlib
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

import audit_log  # noqa: E402
from adapters import AdapterError, MockAdapter  # noqa: E402

from flow.engine import (  # noqa: E402
    CHECKPOINT_BUDGET_EXCEEDED,
    CHECKPOINT_DELIVER_GATE_HARD_FAIL,
    CHECKPOINT_INFLIGHT_RECOVERY,
    CHECKPOINT_MISSION_START,
    EXIT_DONE,
    EXIT_ENDED,
    EXIT_PAUSED,
    FlowEngine,
    compute_decision_digest,
)
from flow.state import (  # noqa: E402
    EFFECT_DONE,
    EFFECT_INTENT,
    PHASE_APPLIED,
    PHASE_CONSUMED,
    PHASE_VALIDATED,
    ROLE_DELIVER,
    ROLE_PLAN,
    STATE_DELIVER_PENDING,
    STATE_DONE,
    STATE_HALTED,
    STATE_PLAN_PENDING,
    FlowHardFail,
    InFlightOp,
    WorkspaceFingerprint,
    workspace_fingerprint,
)
from _flow_test_support import (  # noqa: E402
    FakeClock,
    flow_charter,
    git,
    make_git_repo,
    read_state_json,
    valid_plan_verdict,
    write_decision,
    write_requirement,
)

FLOW_ID = "flow-eng-1"


class EngineTestBase(unittest.TestCase):
    """One temp home per test: repo/ (git), run/ (run home OUTSIDE the repo so
    engine writes never move workspace fingerprints), requirement.md."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.repo = make_git_repo(self.tmp)
        self.run_dir = os.path.join(self.tmp, "run")
        self.requirement = write_requirement(self.tmp)
        self.charter = flow_charter()
        self.clock = FakeClock()

    def engine(self, canned=None, charter=None, requirement="default",
               clock=None) -> FlowEngine:
        adapters = {role: MockAdapter(dict(canned or {}), harness="mock")
                    for role in ("plan", "plan_review", "deliver", "qa")}
        return FlowEngine(
            charter if charter is not None else self.charter,
            self.repo,
            adapters=adapters,
            flow_id=FLOW_ID,
            run_dir=self.run_dir,
            clock=clock or self.clock,
            requirement_path=(self.requirement if requirement == "default"
                              else requirement),
        )

    def start_paused(self, canned=None) -> FlowEngine:
        eng = self.engine(canned=canned)
        rc = eng.run()
        self.assertEqual(rc, EXIT_PAUSED)
        return eng

    def proceed_to_plan_pending(self, eng: FlowEngine) -> FlowEngine:
        dp = os.path.join(self.tmp, "d-proceed.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        return eng

    def ledger_path(self) -> str:
        return os.path.join(self.run_dir, "audit", f"flow-{FLOW_ID}.jsonl")

    def ledger_events(self):
        return audit_log.read_events(self.ledger_path())


class FreshStartTests(EngineTestBase):
    def test_fresh_start_snapshots_requirement_and_fires_mission_start_before_any_spawn(self):
        eng = self.engine()
        rc = eng.run()
        self.assertEqual(rc, EXIT_PAUSED)
        # requirement snapshot in the run home + sha256 recorded in state
        snap_path = os.path.join(self.run_dir, "requirement.snapshot.md")
        self.assertTrue(os.path.isfile(snap_path))
        st = read_state_json(self.run_dir)
        self.assertEqual(st["requirement_snapshot"]["path"],
                         "requirement.snapshot.md")
        self.assertRegex(st["requirement_snapshot"]["sha256"], r"^[0-9a-f]{64}$")
        # mission_start fired BEFORE any spawn
        self.assertEqual(st["spawn_count"], 0)
        self.assertEqual(st["state"], STATE_HALTED)
        self.assertEqual(st["halt"]["checkpoint_id"], CHECKPOINT_MISSION_START)
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_PLAN_PENDING)
        transcripts = os.path.join(self.run_dir, "audit", "transcripts")
        self.assertFalse(os.path.isdir(transcripts) and os.listdir(transcripts))
        # a checkpoint FILE exists and its digest matches the recorded instance
        ck = os.path.join(self.run_dir, st["halt"]["checkpoint_path"])
        self.assertTrue(os.path.isfile(ck))
        # spawn adapters were never touched
        for a in eng.adapters.values():
            self.assertEqual(a.history, [])

    def test_checkpoint_md_carries_digest_and_decision_authoring_aid(self):
        # E2E P1-6: the runbooks say "copy the digest from the checkpoint
        # md" — the md must actually carry the instance digest, a fill-in
        # decision skeleton, and the decision_digest recipe.
        eng = self.start_paused()
        halt = eng.state.halt
        cp = os.path.join(self.run_dir, halt["checkpoint_path"])
        with open(cp, "rb") as fh:
            raw = fh.read()
        body = raw.decode("utf-8")
        self.assertIn("# Decision authoring", body)
        self.assertIn(halt["checkpoint_digest"], body)
        self.assertIn('"schema": "flow-checkpoint-decision@1"', body)
        self.assertIn(f'"flow_id": "{FLOW_ID}"', body)
        self.assertIn('"checkpoint_id": "mission_start"', body)
        self.assertIn("decision_digest recipe", body)
        # The INSTANCE digest covers exactly the content ABOVE the appended
        # authoring section (the binding semantics stay unchanged).
        marker = raw.index(b"\n# Decision authoring")
        self.assertEqual(hashlib.sha256(raw[:marker]).hexdigest(),
                         halt["checkpoint_digest"])
        # NON-VACUITY: the documented recipe (json.dumps sorted keys, compact
        # separators, decision_digest popped) reproduces the engine's own
        # compute_decision_digest on a real decision file.
        dp = os.path.join(self.tmp, "d-recipe.json")
        decision = write_decision(dp, FLOW_ID, halt, "proceed")
        with open(dp, encoding="utf-8") as fh:
            d = json.load(fh)
        d.pop("decision_digest", None)
        recipe_digest = hashlib.sha256(json.dumps(
            d, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(recipe_digest, decision["decision_digest"])
        self.assertEqual(recipe_digest, compute_decision_digest(decision))

    def test_fresh_start_refuses_existing_state(self):
        self.start_paused()
        with self.assertRaises(FlowHardFail) as ctx:
            self.engine().run()
        self.assertIn("state.json", ctx.exception.reason)

    def test_fresh_start_requires_requirement(self):
        eng = self.engine(requirement=None)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run()
        self.assertIn("requirement", ctx.exception.reason)

    def test_engine_refuses_non_flow_charter(self):
        legacy = flow_charter()
        legacy["orchestration_mode"] = "delivery"
        with self.assertRaises(FlowHardFail):
            self.engine(charter=legacy)

    def test_rerun_while_paused_is_idempotent(self):
        eng = self.start_paused()
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)


class DecisionIngestionTests(EngineTestBase):
    def test_proceed_happy_path_three_phases_and_consumed_move(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        decision = write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        self.assertEqual(eng.state.state, STATE_PLAN_PENDING)
        self.assertIsNone(eng.state.halt)
        st = read_state_json(self.run_dir)
        self.assertEqual([e["phase"] for e in st["decision_journal"]],
                         [PHASE_CONSUMED])
        self.assertEqual(st["decision_journal"][0]["decision"], decision)
        # the decision file MOVED into checkpoints/consumed/
        self.assertFalse(os.path.exists(dp))
        consumed = os.path.join(self.run_dir, "checkpoints", "consumed",
                                f"{decision['decision_digest']}.json")
        self.assertTrue(os.path.isfile(consumed))
        # audit trail carries all three phases
        types = [e["type"] for e in self.ledger_events()]
        for t in ("decision_validated", "decision_applied", "decision_consumed"):
            self.assertIn(t, types)

    def test_abort_decision_ends_the_flow_rc11(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "abort")
        eng.ingest_decision(dp)
        self.assertEqual(eng.run(resume=True), EXIT_ENDED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["state"], STATE_HALTED)
        self.assertEqual(st["halt"]["halt_resume_state"], "")
        self.assertIn("aborted", st["halt"]["reason"])

    def test_tampered_content_digest_mismatch_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        decision = write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        decision["note"] = "tampered after signing"  # digest now stale
        with open(dp, "w", encoding="utf-8") as fh:
            json.dump(decision, fh)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("decision_digest", ctx.exception.reason)
        self.assertEqual(eng.state.decision_journal, [])

    def test_wrong_flow_id_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        write_decision(dp, "some-other-flow", eng.state.halt, "proceed")
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("flow_id", ctx.exception.reason)

    def test_stale_checkpoint_instance_digest_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed",
                       checkpoint_digest="0" * 64)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("digest mismatch", ctx.exception.reason)

    def test_wrong_checkpoint_id_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        # schema-valid pairing (inflight_recovery + respawn) but NOT the live pause
        write_decision(dp, FLOW_ID, eng.state.halt, "respawn",
                       checkpoint_id=CHECKPOINT_INFLIGHT_RECOVERY)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("live pause", ctx.exception.reason)

    def test_schema_invalid_decision_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        # mission_start binds only proceed|abort — `retry` is schema-invalid here
        write_decision(dp, FLOW_ID, eng.state.halt, "retry")
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("schema", ctx.exception.reason)
        self.assertEqual(eng.state.decision_journal, [])

    def test_duplicate_consumption_rejected(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        decision = write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        # author a byte-identical copy (the original moved to consumed/)
        dp2 = os.path.join(self.tmp, "d-copy.json")
        with open(dp2, "w", encoding="utf-8") as fh:
            json.dump(decision, fh)
        eng2 = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.ingest_decision(dp2)
        self.assertIn("duplicate", ctx.exception.reason)

    def test_decision_with_no_pending_checkpoint_rejected(self):
        eng = self.start_paused()
        halt = dict(eng.state.halt)
        self.proceed_to_plan_pending(eng)
        dp = os.path.join(self.tmp, "d2.json")
        write_decision(dp, FLOW_ID, halt, "abort",
                       signed_at="2026-07-30T09:59:59Z")
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("no checkpoint", ctx.exception.reason)

    def test_unregistered_action_kind_refused_before_journaling(self):
        # deliver_gate_hard_fail allows `retry`, whose applier lands in
        # Cluster C — the chassis must refuse BEFORE writing any journal phase.
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        with self.assertRaises(FlowHardFail):
            eng.run(resume=True)  # plan_pending stub (Cluster B) raises
        # craft a real hard-fail pause via the spawn boundary instead
        eng2 = self.engine()  # adapters with no canned responses
        eng2.register_handler(
            STATE_PLAN_PENDING, lambda: eng2._spawn(ROLE_PLAN, "p", "plan"))
        rc = eng2.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(eng2.state.halt["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        journal_before = len(eng2.state.decision_journal)
        dp = os.path.join(self.tmp, "d-retry.json")
        write_decision(dp, FLOW_ID, eng2.state.halt, "retry")
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.ingest_decision(dp)
        self.assertIn("no registered applier", ctx.exception.reason)
        self.assertEqual(len(eng2.state.decision_journal), journal_before)
        self.assertTrue(os.path.isfile(dp))  # never consumed


class JournalCrashReconcileTests(EngineTestBase):
    def test_crash_between_validated_and_applied_reconciles_idempotently(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        decision = write_decision(dp, FLOW_ID, eng.state.halt, "proceed")

        class Boom(RuntimeError):
            pass

        def crash_applier(entry):
            raise Boom("simulated crash after the validated persist")

        eng._decision_appliers["proceed"] = crash_applier
        with self.assertRaises(Boom):
            eng.ingest_decision(dp)
        st = read_state_json(self.run_dir)
        self.assertEqual([e["phase"] for e in st["decision_journal"]],
                         [PHASE_VALIDATED])
        self.assertEqual(st["state"], STATE_HALTED)  # transition NOT applied

        # rebuild from disk — resume reconciliation applies + consumes, then
        # the plan_pending stub (Cluster B) raises.
        eng2 = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.run(resume=True)
        self.assertIn("Cluster B", ctx.exception.reason)
        st = read_state_json(self.run_dir)
        self.assertEqual([e["phase"] for e in st["decision_journal"]],
                         [PHASE_CONSUMED])
        self.assertEqual(st["state"], STATE_PLAN_PENDING)
        # consumed materialized from the journal (original path unknown after
        # a crash); the journaled content is the authority
        consumed = os.path.join(self.run_dir, "checkpoints", "consumed",
                                f"{decision['decision_digest']}.json")
        self.assertTrue(os.path.isfile(consumed))
        with open(consumed, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), decision)

    def test_crash_between_applied_and_consumed_redoes_cleanup_only(self):
        eng = self.start_paused()
        dp = os.path.join(self.tmp, "d.json")
        decision = write_decision(dp, FLOW_ID, eng.state.halt, "proceed")

        class Boom(RuntimeError):
            pass

        def crash_finalize(entry, source_path):
            raise Boom("simulated crash after the applied persist")

        eng._finalize_consumed = crash_finalize
        with self.assertRaises(Boom):
            eng.ingest_decision(dp)
        st = read_state_json(self.run_dir)
        self.assertEqual([e["phase"] for e in st["decision_journal"]],
                         [PHASE_APPLIED])
        self.assertEqual(st["state"], STATE_PLAN_PENDING)  # already applied

        eng2 = self.engine()
        with self.assertRaises(FlowHardFail):
            eng2.run(resume=True)  # stub; reconciliation ran first
        st = read_state_json(self.run_dir)
        self.assertEqual([e["phase"] for e in st["decision_journal"]],
                         [PHASE_CONSUMED])
        self.assertEqual(st["state"], STATE_PLAN_PENDING)  # applied ONCE
        consumed = os.path.join(self.run_dir, "checkpoints", "consumed",
                                f"{decision['decision_digest']}.json")
        self.assertTrue(os.path.isfile(consumed))


class InFlightReconcileTests(EngineTestBase):
    def _park_in_flight(self, role: str, state: str,
                        fp: WorkspaceFingerprint) -> None:
        """Persist a state carrying an unclosed InFlightOp (the on-disk shape a
        crash mid-spawn leaves behind)."""
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        eng.state.state = state
        eng.state.spawn_count += 1
        eng.state.in_flight_op = InFlightOp(
            attempt_id=f"{FLOW_ID}-a{eng.state.spawn_count:04d}", role=role,
            pre_spawn_fingerprint=fp, started_at="2026-07-30T00:10:00Z")
        eng._save_state()

    def test_read_only_role_safe_respawn(self):
        fp = workspace_fingerprint(self.repo)
        self._park_in_flight(ROLE_PLAN, STATE_PLAN_PENDING, fp)
        # even with a MOVED workspace, a read-only role safe-respawns
        with open(os.path.join(self.repo, "moved.txt"), "w") as fh:
            fh.write("x\n")
        eng = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)  # plan_pending stub raises AFTER reconcile
        self.assertIn("Cluster B", ctx.exception.reason)
        st = read_state_json(self.run_dir)
        self.assertNotIn("in_flight_op", st)
        types = [e["type"] for e in self.ledger_events()]
        self.assertIn("inflight_respawn", types)

    def test_mutating_role_fingerprint_identical_respawns(self):
        fp = workspace_fingerprint(self.repo)
        self._park_in_flight(ROLE_DELIVER, STATE_DELIVER_PENDING, fp)
        eng = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)  # deliver_pending stub (Cluster C)
        self.assertIn("Cluster C", ctx.exception.reason)
        st = read_state_json(self.run_dir)
        self.assertNotIn("in_flight_op", st)

    def test_mutating_role_fingerprint_drift_escalates_inflight_recovery(self):
        fp = workspace_fingerprint(self.repo)
        self._park_in_flight(ROLE_DELIVER, STATE_DELIVER_PENDING, fp)
        with open(os.path.join(self.repo, "halfdone.txt"), "w") as fh:
            fh.write("dirty half-finished work\n")
        eng = self.engine()
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)  # NO respawn, NO stub — human first
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("in_flight_op", st)  # NOT silently discarded
        # the checkpoint presents a component-level fingerprint diff summary
        ck = os.path.join(self.run_dir, st["halt"]["checkpoint_path"])
        with open(ck, "r", encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn("untracked_hash", body)
        self.assertIn("Fingerprint diff", body)

    def test_detached_head_never_matches_a_recorded_fingerprint(self):
        fp = workspace_fingerprint(self.repo)
        self._park_in_flight(ROLE_DELIVER, STATE_DELIVER_PENDING, fp)
        git(self.repo, "checkout", "-q", "--detach")
        eng = self.engine()
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        ck = os.path.join(self.run_dir, st["halt"]["checkpoint_path"])
        with open(ck, "r", encoding="utf-8") as fh:
            self.assertIn("DETACHED", fh.read())

    def test_respawn_decision_reenters_the_dispatching_state(self):
        fp = workspace_fingerprint(self.repo)
        self._park_in_flight(ROLE_DELIVER, STATE_DELIVER_PENDING, fp)
        with open(os.path.join(self.repo, "halfdone.txt"), "w") as fh:
            fh.write("x\n")
        eng = self.engine()
        self.assertEqual(eng.run(resume=True), EXIT_PAUSED)
        dp = os.path.join(self.tmp, "d-respawn.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "respawn")
        eng.ingest_decision(dp)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["state"], STATE_DELIVER_PENDING)
        self.assertNotIn("in_flight_op", st)  # abandoned attempt cleared
        self.assertIsNone(eng.state.halt)


class EffectJournalTests(EngineTestBase):
    """The generic external-effect machinery, driven through the ONE
    Cluster-A-wired shape (revert_and_resume) with a SYNTHETIC executor —
    the real git revert executor lands in Cluster D."""

    def _paused_at_inflight_recovery(self):
        fp = workspace_fingerprint(self.repo)
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        eng.state.state = STATE_DELIVER_PENDING
        eng.state.spawn_count += 1
        eng.state.in_flight_op = InFlightOp(
            attempt_id=f"{FLOW_ID}-a0001", role=ROLE_DELIVER,
            pre_spawn_fingerprint=fp, started_at="t")
        eng._save_state()
        self.offending = os.path.join(self.repo, "halfdone.txt")
        with open(self.offending, "w") as fh:
            fh.write("x\n")
        eng2 = self.engine()
        self.assertEqual(eng2.run(resume=True), EXIT_PAUSED)
        self.assertEqual(eng2.state.halt["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        return eng2, fp

    def _revert_decision(self, eng, target_fp) -> str:
        dp = os.path.join(self.tmp, "d-revert.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "revert_and_resume",
                       action_fields={
                           "target_fingerprint": target_fp.to_dict()})
        return dp

    def _synthetic_executor(self, target_key="target_fingerprint"):
        calls = []

        def executor(payload, pre_fp):
            calls.append(payload)
            # the synthetic "revert": remove whatever the scenario scattered
            for leftover in (self.offending,
                             os.path.join(self.repo, "partial-effect.txt")):
                if os.path.exists(leftover):
                    os.unlink(leftover)
            return WorkspaceFingerprint.from_dict(payload[target_key])
        executor.calls = calls
        return executor

    def test_no_executor_registered_refused_before_journaling(self):
        eng, fp = self._paused_at_inflight_recovery()
        journal_before = len(eng.state.decision_journal)  # the proceed entry
        dp = self._revert_decision(eng, fp)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.ingest_decision(dp)
        self.assertIn("effect executor", ctx.exception.reason)
        self.assertEqual(len(eng.state.decision_journal), journal_before)
        self.assertTrue(os.path.isfile(dp))

    def test_effect_intent_execute_verify_commit_happy_path(self):
        eng, fp = self._paused_at_inflight_recovery()
        executor = self._synthetic_executor()
        eng.register_effect_executor("revert_and_resume", executor)
        dp = self._revert_decision(eng, fp)
        eng.ingest_decision(dp)
        self.assertEqual(len(executor.calls), 1)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["state"], STATE_DELIVER_PENDING)
        entry = st["decision_journal"][-1]  # [0] = the earlier proceed entry
        self.assertEqual(entry["phase"], PHASE_CONSUMED)
        effects = entry["effect_journal"]
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]["status"], EFFECT_DONE)
        self.assertEqual(effects[0]["action_kind"], "revert_and_resume")
        # verified post fingerprint == the decision's target
        self.assertEqual(effects[0]["post_fingerprint"], fp.to_dict())
        types = [e["type"] for e in self.ledger_events()]
        self.assertIn("effect_intent", types)
        self.assertIn("effect_done", types)

    def test_effect_post_fingerprint_mismatch_escalates_resumably(self):
        # Cluster D verification P1-1(b): the effect EXECUTED but missed its
        # declared target — this is a half-done external effect and must
        # stay RESUMABLE. The old behavior fired deliver_gate_hard_fail
        # while state=='halted', baking 'halted' into halt_resume_state —
        # a later human `retry` then dead-ended as ENDED (rc11).
        eng, fp = self._paused_at_inflight_recovery()

        def bad_executor(payload, pre_fp):
            # does NOT remove the offending file, yet claims the target
            return WorkspaceFingerprint.from_dict(payload["target_fingerprint"])
        eng.register_effect_executor("revert_and_resume", bad_executor)
        dp = self._revert_decision(eng, fp)
        eng.ingest_decision(dp)  # no raise: a NEW recorded pause instead
        halt = eng.state.halt
        self.assertEqual(halt["checkpoint_id"], CHECKPOINT_INFLIGHT_RECOVERY)
        # The LIVE pause's resume target is carried forward — never the
        # literal 'halted' (the engine.py:1146 pattern, on this branch too).
        self.assertEqual(halt["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("post-fingerprint mismatch", halt["reason"])
        # The decision stays validated-not-applied; the superseded pause
        # orphans it on later resumes (never a poisoned re-drive).
        entry = eng.state.decision_journal[-1]
        self.assertEqual(entry.phase, PHASE_VALIDATED)
        self.assertEqual(entry.effect_journal[-1].status, EFFECT_INTENT)
        types = [e["type"] for e in self.ledger_events()]
        self.assertIn("effect_post_mismatch", types)

    def test_crash_after_intent_before_execute_redoes_effect(self):
        eng, fp = self._paused_at_inflight_recovery()

        class Boom(RuntimeError):
            pass

        def crashing_executor(payload, pre_fp):
            raise Boom("crash between intent persist and execution")
        eng.register_effect_executor("revert_and_resume", crashing_executor)
        dp = self._revert_decision(eng, fp)
        with self.assertRaises(Boom):
            eng.ingest_decision(dp)
        st = read_state_json(self.run_dir)
        entry = st["decision_journal"][-1]
        self.assertEqual(entry["phase"], PHASE_VALIDATED)
        self.assertEqual(entry["effect_journal"][0]["status"], EFFECT_INTENT)

        # rebuild with a WORKING executor: workspace still matches the intent's
        # pre-fingerprint ⇒ not-done ⇒ REDO, then apply + consume.
        eng2 = self.engine()
        executor = self._synthetic_executor()
        eng2.register_effect_executor("revert_and_resume", executor)
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.run(resume=True)  # deliver_pending stub AFTER reconcile
        self.assertIn("Cluster C", ctx.exception.reason)
        self.assertEqual(len(executor.calls), 1)
        st = read_state_json(self.run_dir)
        entry = st["decision_journal"][-1]
        self.assertEqual(entry["phase"], PHASE_CONSUMED)
        self.assertEqual(entry["effect_journal"][0]["status"], EFFECT_DONE)
        self.assertEqual(st["state"], STATE_DELIVER_PENDING)

    def test_half_done_effect_escalates_to_inflight_recovery(self):
        eng, fp = self._paused_at_inflight_recovery()

        class Boom(RuntimeError):
            pass

        def half_doing_executor(payload, pre_fp):
            # mutates the workspace, then dies before the done-mark
            with open(os.path.join(self.repo, "partial-effect.txt"), "w") as fh:
                fh.write("partial\n")
            raise Boom("crash mid-effect")
        eng.register_effect_executor("revert_and_resume", half_doing_executor)
        dp = self._revert_decision(eng, fp)
        with self.assertRaises(Boom):
            eng.ingest_decision(dp)

        # rebuild: the workspace no longer matches the recorded pre-effect
        # fingerprint and there is no done record ⇒ HALF-DONE ⇒ human, never a
        # silent re-execution.
        eng2 = self.engine()
        executor = self._synthetic_executor()
        eng2.register_effect_executor("revert_and_resume", executor)
        rc = eng2.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        self.assertEqual(executor.calls, [])  # NOT re-executed
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        # P0 (verification round): the escalation carries FORWARD the original
        # pause's resume target — never the literal 'halted' (which would make
        # every later resolution dead-end as ENDED).
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_DELIVER_PENDING)
        self.assertIn("HALF-DONE",
                      open(os.path.join(self.run_dir,
                                        st["halt"]["checkpoint_path"]),
                           encoding="utf-8").read())
        entry = st["decision_journal"][-1]
        self.assertEqual(entry["phase"], PHASE_VALIDATED)
        self.assertEqual(entry["effect_journal"][0]["status"], EFFECT_INTENT)

    def test_half_done_escalation_then_revert_decision_resumes_original_target(self):
        """P0 follow-through (verification round): crash mid-effect →
        escalation → the human's revert_and_resume against the LIVE pause →
        the flow RESUMES driving toward the ORIGINAL resume target — never a
        terminal ENDED. Every step uses a FRESH engine (the CLI reality)."""
        eng, fp = self._paused_at_inflight_recovery()  # pause #1 → deliver_pending

        class Boom(RuntimeError):
            pass

        def half_doing_executor(payload, pre_fp):
            with open(os.path.join(self.repo, "partial-effect.txt"), "w") as fh:
                fh.write("partial\n")
            raise Boom("crash mid-effect")
        eng.register_effect_executor("revert_and_resume", half_doing_executor)
        dp = self._revert_decision(eng, fp)
        with self.assertRaises(Boom):
            eng.ingest_decision(dp)

        # fresh engine: reconcile finds the half-done effect → escalation
        # (pause #2) CARRYING the original resume target (the P0 fix).
        eng2 = self.engine()
        self.assertEqual(eng2.run(resume=True), EXIT_PAUSED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_INFLIGHT_RECOVERY)
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_DELIVER_PENDING)

        # ANOTHER fresh engine ingests the human's revert decision authored
        # against the LIVE pause (#2). The orphaned first revert entry must
        # NOT re-fire a new escalation instance and invalidate this decision.
        eng3 = self.engine()
        executor = self._synthetic_executor()
        eng3.register_effect_executor("revert_and_resume", executor)
        dp2 = os.path.join(self.tmp, "d-revert-2.json")
        write_decision(dp2, FLOW_ID, st["halt"], "revert_and_resume",
                       action_fields={"target_fingerprint": fp.to_dict()})
        eng3.ingest_decision(dp2)
        self.assertEqual(len(executor.calls), 1)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["state"], STATE_DELIVER_PENDING)  # NOT halted/ENDED
        self.assertNotIn("in_flight_op", st)
        self.assertEqual(st["decision_journal"][-1]["phase"], PHASE_CONSUMED)
        # the abandoned first revert stays journaled as an orphan artifact
        self.assertEqual(st["decision_journal"][1]["phase"], PHASE_VALIDATED)

        # and the flow actually DRIVES again toward the original target: a
        # fresh resume reaches the deliver_pending handler (Cluster C stub) —
        # it is NOT a terminal rc11 ENDED.
        eng4 = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng4.run(resume=True)
        self.assertIn("Cluster C", ctx.exception.reason)


class _KillerAdapter(MockAdapter):
    """Simulates a hard kill INSIDE adapter.spawn — a raw exception, NOT an
    AdapterError (P2-1: pins the persist-before-dispatch ordering)."""

    def spawn(self, role, prompt, tools, schema, **kw):
        raise RuntimeError("killed inside adapter.spawn")


class SpawnBoundaryTests(EngineTestBase):
    def test_kill_inside_adapter_pins_persist_before_dispatch(self):
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        eng.adapters["plan"] = _KillerAdapter({}, harness="mock")
        eng.register_handler(
            STATE_PLAN_PENDING, lambda: eng._spawn(ROLE_PLAN, "kill prompt",
                                                   "plan"))
        with self.assertRaises(RuntimeError):
            eng.run(resume=True)
        # the bumped spawn_count + open InFlightOp were persisted BEFORE the
        # dispatch, so the crash is visible on disk (engine _spawn ordering)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["spawn_count"], 1)
        self.assertEqual(st["in_flight_op"]["role"], ROLE_PLAN)
        self.assertEqual(st["in_flight_op"]["attempt_id"], f"{FLOW_ID}-a0001")
        self.assertRegex(
            st["in_flight_op"]["pre_spawn_fingerprint"]["head_oid"],
            r"^[0-9a-f]{40}")
        # ...and the AS-DISPATCHED prompt transcript already exists; no output
        tdir = os.path.join(self.run_dir, "audit", "transcripts")
        with open(os.path.join(tdir, "0001__plan__prompt.md")) as fh:
            self.assertIn("kill prompt", fh.read())
        self.assertFalse(os.path.exists(
            os.path.join(tdir, "0001__plan__output.json")))
    def test_adapter_error_becomes_gate_hard_fail_checkpoint(self):
        eng = self.start_paused()  # adapters carry NO canned responses
        self.proceed_to_plan_pending(eng)
        eng.register_handler(
            STATE_PLAN_PENDING, lambda: eng._spawn(ROLE_PLAN, "prompt", "plan"))
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)  # checkpointed pause, not a crash
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_PLAN_PENDING)
        # transport failure ⇒ the in-flight op stays OPEN (unknown whether the
        # workspace moved; resume reconciles by fingerprint)
        self.assertIn("in_flight_op", st)
        spawn_events = [e for e in self.ledger_events() if e["type"] == "spawn"]
        self.assertEqual(spawn_events[-1]["payload"]["verdict_ref"],
                         "adapter_error")
        # the dispatched prompt was transcribed BEFORE the failure
        self.assertTrue(os.path.isfile(os.path.join(
            self.run_dir, "audit", "transcripts", "0001__plan__prompt.md")))

    def test_schema_invalid_verdict_becomes_gate_hard_fail(self):
        eng = self.engine(canned={("plan",): {"bogus": True}})
        eng.run()
        self.proceed_to_plan_pending(eng)
        eng.register_handler(
            STATE_PLAN_PENDING, lambda: eng._spawn(ROLE_PLAN, "prompt", "plan"))
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("schema validation", st["halt"]["reason"])
        # the spawn CONCLUDED: output captured for audit, op closed
        self.assertNotIn("in_flight_op", st)
        self.assertTrue(os.path.isfile(os.path.join(
            self.run_dir, "audit", "transcripts", "0001__plan__output.json")))
        spawn_events = [e for e in self.ledger_events() if e["type"] == "spawn"]
        self.assertEqual(spawn_events[-1]["payload"]["verdict_ref"], "invalid")

    def test_valid_spawn_round_trips_and_transcribes(self):
        verdict = valid_plan_verdict()
        eng = self.engine(canned={("plan", 0): verdict})
        eng.run()
        self.proceed_to_plan_pending(eng)
        seen = {}

        def handler():
            seen["verdict"] = eng._spawn(ROLE_PLAN, "the plan prompt", "plan")
            eng.state.state = STATE_DONE  # end the drive cleanly
        eng.register_handler(STATE_PLAN_PENDING, handler)
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_DONE)
        self.assertEqual(seen["verdict"], verdict)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["spawn_count"], 1)
        self.assertNotIn("in_flight_op", st)
        tdir = os.path.join(self.run_dir, "audit", "transcripts")
        self.assertEqual(sorted(os.listdir(tdir)),
                         ["0001__plan__output.json", "0001__plan__prompt.md"])
        with open(os.path.join(tdir, "0001__plan__prompt.md")) as fh:
            self.assertIn("the plan prompt", fh.read())
        spawn_events = [e for e in self.ledger_events() if e["type"] == "spawn"]
        self.assertEqual(spawn_events[-1]["payload"]["verdict_ref"], "valid")

    def test_monotone_spawn_seq_across_crash_no_transcript_clobber(self):
        verdict = valid_plan_verdict()
        eng = self.engine(canned={("plan",): verdict})
        eng.run()
        self.proceed_to_plan_pending(eng)
        eng._spawn(ROLE_PLAN, "prompt one", "plan")
        self.assertEqual(eng.state.spawn_count, 1)
        # crash + rebuild: spawn_count was persisted BEFORE the spawn, so the
        # next attempt takes seq 2 and 0001 is never clobbered.
        eng2 = self.engine(canned={("plan",): verdict})
        eng2._resume_preflight()
        eng2._spawn(ROLE_PLAN, "prompt two", "plan")
        st = read_state_json(self.run_dir)
        self.assertEqual(st["spawn_count"], 2)
        tdir = os.path.join(self.run_dir, "audit", "transcripts")
        names = sorted(os.listdir(tdir))
        self.assertIn("0001__plan__prompt.md", names)
        self.assertIn("0002__plan__prompt.md", names)
        with open(os.path.join(tdir, "0001__plan__prompt.md")) as fh:
            self.assertIn("prompt one", fh.read())
        with open(os.path.join(tdir, "0002__plan__prompt.md")) as fh:
            self.assertIn("prompt two", fh.read())

    def test_mutating_spawn_rejects_detached_head_pre_spawn(self):
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        eng.state.state = STATE_DELIVER_PENDING
        eng._save_state()
        git(self.repo, "checkout", "-q", "--detach")
        eng.register_handler(
            STATE_DELIVER_PENDING,
            lambda: eng._spawn(ROLE_DELIVER, "p", "deliver"))
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"],
                         CHECKPOINT_DELIVER_GATE_HARD_FAIL)
        self.assertIn("detached HEAD", st["halt"]["reason"])
        self.assertEqual(st["spawn_count"], 0)  # refused BEFORE dispatch

    def test_signoff_fresh_hook_fails_closed_and_is_pluggable(self):
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        eng.state.signoff_ref = "signoff/plan-signoff.json"
        eng.state.state = STATE_DELIVER_PENDING
        eng._save_state()
        # UNWIRED verifier + an existing signoff ⇒ fail-closed refusal
        with self.assertRaises(FlowHardFail) as ctx:
            eng._assert_signoff_fresh()
        self.assertIn("Cluster B", ctx.exception.reason)
        # a registered verifier is CALLED (and its verdict is authoritative)
        calls = []
        eng.set_signoff_freshness_check(lambda e: calls.append(e))
        eng._assert_signoff_fresh()
        self.assertEqual(calls, [eng])


class BudgetTests(EngineTestBase):
    def test_injected_clock_budget_halt(self):
        charter = flow_charter(budget={"max_wall_clock_minutes": 10})
        clock = FakeClock()
        adapters = {r: MockAdapter({}, harness="mock")
                    for r in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(charter, self.repo, adapters=adapters,
                         flow_id=FLOW_ID, run_dir=self.run_dir, clock=clock,
                         requirement_path=self.requirement)
        self.assertEqual(eng.run(), EXIT_PAUSED)  # mission_start
        dp = os.path.join(self.tmp, "d.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        clock.advance(minutes=30)  # jump PAST the 10-minute cap
        rc = eng.run(resume=True)
        self.assertEqual(rc, EXIT_PAUSED)
        st = read_state_json(self.run_dir)
        self.assertEqual(st["halt"]["checkpoint_id"], CHECKPOINT_BUDGET_EXCEEDED)
        self.assertEqual(st["halt"]["halt_resume_state"], STATE_PLAN_PENDING)
        types = [e["type"] for e in audit_log.read_events(self.ledger_path())]
        self.assertIn("budget_exceeded", types)

    def test_within_budget_does_not_halt(self):
        charter = flow_charter(budget={"max_wall_clock_minutes": 10})
        clock = FakeClock()
        adapters = {r: MockAdapter({}, harness="mock")
                    for r in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(charter, self.repo, adapters=adapters,
                         flow_id=FLOW_ID, run_dir=self.run_dir, clock=clock,
                         requirement_path=self.requirement)
        eng.run()
        dp = os.path.join(self.tmp, "d.json")
        write_decision(dp, FLOW_ID, eng.state.halt, "proceed")
        eng.ingest_decision(dp)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)  # reaches the plan_pending stub, NOT budget
        self.assertIn("Cluster B", ctx.exception.reason)


class ResumeGuardTests(EngineTestBase):
    def test_resume_refuses_missing_state(self):
        eng = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("cannot resume", ctx.exception.reason)

    def test_resume_refuses_legacy_delivery_state(self):
        os.makedirs(self.run_dir, exist_ok=True)
        with open(os.path.join(self.run_dir, "state.json"), "w") as fh:
            json.dump({"loop_id": "loop-1", "subsprint_id": "s1",
                       "state": "dev_pending"}, fh)
        eng = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("both-ways guard", ctx.exception.reason)

    def test_resume_refuses_charter_drift(self):
        self.start_paused()
        drifted = flow_charter(budget={"max_wall_clock_minutes": 9999})
        eng = self.engine(charter=drifted)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("charter", ctx.exception.reason.lower())

    def test_resume_refuses_wrong_flow_id_run_home(self):
        self.start_paused()
        adapters = {r: MockAdapter({}, harness="mock")
                    for r in ("plan", "plan_review", "deliver", "qa")}
        eng = FlowEngine(self.charter, self.repo, adapters=adapters,
                         flow_id="some-other-id", run_dir=self.run_dir,
                         clock=self.clock)
        with self.assertRaises(FlowHardFail) as ctx:
            eng.run(resume=True)
        self.assertIn("flow_id", ctx.exception.reason)

    def test_audit_chain_verifies_after_full_pause_decision_cycle(self):
        eng = self.start_paused()
        self.proceed_to_plan_pending(eng)
        res = audit_log.verify_chain(self.ledger_path())
        self.assertTrue(res.ok)
        self.assertGreaterEqual(res.count, 5)

    def test_resume_refuses_tampered_ledger(self):
        eng = self.start_paused()
        events = audit_log.read_events(self.ledger_path())
        events[0]["payload"]["charter_hash"] = "0" * 64  # tamper an event body
        with open(self.ledger_path(), "w", encoding="utf-8") as fh:
            for e in events:
                fh.write(audit_log.canonical_json(e) + "\n")
        eng2 = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.run(resume=True)
        self.assertIn("audit chain", ctx.exception.reason)

    def test_resume_refuses_foreign_chain_head(self):
        self.start_paused()
        st = read_state_json(self.run_dir)
        st["audit_chain_head"] = "9" * 64  # not an event hash of this ledger
        with open(os.path.join(self.run_dir, "state.json"), "w") as fh:
            json.dump(st, fh)
        eng2 = self.engine()
        with self.assertRaises(FlowHardFail) as ctx:
            eng2.run(resume=True)
        self.assertIn("audit_chain_head", ctx.exception.reason)

    def test_persisted_state_always_validates_against_the_real_schema(self):
        from jsonschema import Draft202012Validator
        with open(os.path.join(_REPO_ROOT, "schemas", "flow",
                               "flow-state.schema.json")) as fh:
            schema = json.load(fh)
        eng = self.start_paused()
        errs = list(Draft202012Validator(schema).iter_errors(
            read_state_json(self.run_dir)))
        self.assertEqual(errs, [])
        self.proceed_to_plan_pending(eng)
        errs = list(Draft202012Validator(schema).iter_errors(
            read_state_json(self.run_dir)))
        self.assertEqual(errs, [])


if __name__ == "__main__":
    unittest.main()
