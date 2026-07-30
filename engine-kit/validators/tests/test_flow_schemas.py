"""Flow-orchestration G1 tests for the 9 schemas/flow/*.schema.json contracts
(stdlib unittest + jsonschema). PLAN §4.3: schema well-formedness, canonical
happy-path instances, and the key FAIL-CLOSED rejections (ship binding fields,
discriminated action payloads, mandatory repro/rationale, evidence pattern)."""

import json
import os
import sys
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_VALIDATORS_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_VALIDATORS_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
if _VALIDATORS_DIR not in sys.path:
    sys.path.insert(0, _VALIDATORS_DIR)

from jsonschema import Draft202012Validator  # noqa: E402

FLOW_SCHEMA_DIR = os.path.join(_REPO_ROOT, "schemas", "flow")

#: PLAN §4.3 — the nine flow schemas, by canonical file name.
EXPECTED_SCHEMAS = (
    "flow-state.schema.json",
    "flow-plan-verdict.schema.json",
    "flow-plan-review-verdict.schema.json",
    "flow-deliver-verdict.schema.json",
    "flow-qa-verdict.schema.json",
    "flow-triage-verdict.schema.json",
    "flow-round-ledger.schema.json",
    "flow-plan-signoff.schema.json",
    "flow-checkpoint-decision.schema.json",
)

SHA = "a" * 64
OID = "b" * 40


def _fingerprint() -> dict:
    """Fresh per-call (tests delete components in place)."""
    return {"head_oid": OID, "symbolic_ref": "refs/heads/feat-x",
            "index_hash": SHA, "tracked_hash": SHA, "untracked_hash": SHA}


def _load(name: str) -> dict:
    with open(os.path.join(FLOW_SCHEMA_DIR, name), encoding="utf-8") as fh:
        return json.load(fh)


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(_load(name))


def _errors(name: str, instance) -> list:
    return list(_validator(name).iter_errors(instance))


class SchemaWellFormednessTests(unittest.TestCase):
    def test_exactly_the_nine_planned_schemas_exist(self):
        found = sorted(f for f in os.listdir(FLOW_SCHEMA_DIR)
                       if f.endswith(".schema.json"))
        self.assertEqual(found, sorted(EXPECTED_SCHEMAS))

    def test_every_schema_is_valid_2020_12(self):
        for name in EXPECTED_SCHEMAS:
            schema = _load(name)
            Draft202012Validator.check_schema(schema)
            self.assertEqual(schema.get("type"), "object", name)
            self.assertIn("$id", schema, name)
            self.assertFalse(schema.get("additionalProperties", False),
                             f"{name} root must be additionalProperties:false")


class FlowStateTests(unittest.TestCase):
    def _state(self):
        return {
            "schema": "flow-state@1", "flow_id": "flow-001",
            "orchestration_mode": "flow", "state": "plan_pending",
            "plan_round": 1, "qa_round": 0, "spawn_count": 1,
            "requirement_snapshot": {"path": "requirement.snapshot.md",
                                     "sha256": SHA},
            "charter_hash": SHA, "decision_journal": [],
            "in_flight_op": {"attempt_id": "a1", "role": "plan",
                             "pre_spawn_fingerprint": _fingerprint(),
                             "started_at": "t"},
            "updated_at": "t",
        }

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-state.schema.json", self._state()), [])

    def test_ten_states_pinned(self):
        enum = _load("flow-state.schema.json")["properties"]["state"]["enum"]
        self.assertEqual(enum, [
            "idle", "plan_pending", "plan_review_pending", "plan_signoff_pending",
            "deliver_pending", "qa_pending", "triage_fix_pending",
            "ship_signoff_pending", "done", "halted"])

    def test_delivery_mode_state_rejected(self):
        s = self._state()
        s["orchestration_mode"] = "delivery"  # the double-sided resume guard
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_fingerprint_requires_all_five_components(self):
        s = self._state()
        del s["in_flight_op"]["pre_spawn_fingerprint"]["symbolic_ref"]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_decision_journal_phase_enum(self):
        s = self._state()
        s["decision_journal"] = [{
            "decision_digest": SHA, "checkpoint_id": "flow_ship_signoff",
            "checkpoint_digest": SHA, "phase": "half-applied", "decision": {}}]
        self.assertTrue(_errors("flow-state.schema.json", s))


class PlanVerdictTests(unittest.TestCase):
    def _verdict(self):
        return {"schema": "flow-plan-verdict@1", "round": 1,
                "plan_markdown": "# Plan\n...",
                "scope": {"do_not_touch": ["src/legacy/**"],
                          "deliberately_not_delivered": []}}

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-plan-verdict.schema.json", self._verdict()), [])

    def test_requested_skills_capped_at_four(self):
        v = self._verdict()
        v["requested_skills"] = ["a", "b", "c", "d", "e"]
        self.assertTrue(_errors("flow-plan-verdict.schema.json", v))

    def test_scope_requires_do_not_touch(self):
        v = self._verdict()
        v["scope"] = {}
        self.assertTrue(_errors("flow-plan-verdict.schema.json", v))


class PlanReviewVerdictTests(unittest.TestCase):
    def _verdict(self):
        return {"schema": "flow-plan-review-verdict@1", "round": 1,
                "decision": "fail", "blocking_count": 1, "summary": "s",
                "findings": [{"id": "F-1", "severity": "P0",
                              "evidence": ["docs/PLAN.md:12-40"],
                              "rationale": "r", "claim_verified": True,
                              "category": "correctness"}]}

    def test_happy_path_valid(self):
        self.assertEqual(
            _errors("flow-plan-review-verdict.schema.json", self._verdict()), [])

    def test_new_fields_are_required(self):
        for field in ("claim_verified", "category"):
            v = self._verdict()
            del v["findings"][0][field]
            self.assertTrue(_errors("flow-plan-review-verdict.schema.json", v),
                            f"{field} must be required")

    def test_layer_field_dropped(self):
        v = self._verdict()
        v["findings"][0]["layer"] = "infra"
        self.assertTrue(_errors("flow-plan-review-verdict.schema.json", v))

    def test_evidence_pattern_reused_from_review_verdict(self):
        for ev, ok in (("a.py:12", True), ("a.py:12-40", True),
                       ("a.py", False), ("a.py:12-", False)):
            v = self._verdict()
            v["findings"][0]["evidence"] = [ev]
            errs = _errors("flow-plan-review-verdict.schema.json", v)
            self.assertEqual(not errs, ok, f"evidence {ev!r}")

    def test_decision_enum_has_no_out_of_scope(self):
        enum = _load("flow-plan-review-verdict.schema.json")[
            "properties"]["decision"]["enum"]
        self.assertEqual(enum, ["pass", "fail"])


class DeliverVerdictTests(unittest.TestCase):
    def _verdict(self):
        return {"schema": "flow-deliver-verdict@1", "summary": "done",
                "gates": [{"name": "pytest", "status": "pass",
                           "output_tail": "10 passed"}],
                "e2e_smoke": {"performed": True, "result": "pass"},
                "commit_refs": ["b" * 40], "known_not_done": []}

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-deliver-verdict.schema.json", self._verdict()), [])

    def test_commit_refs_required_nonempty(self):
        v = self._verdict()
        v["commit_refs"] = []
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v))

    def test_known_not_done_required(self):
        v = self._verdict()
        del v["known_not_done"]
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v))


class QaVerdictTests(unittest.TestCase):
    def _verdict(self):
        return {"schema": "flow-qa-verdict@1", "round": 1, "decision": "fail",
                "blocking_count": 1, "summary": "s",
                "findings": [{"id": "QA-1", "severity": "P1",
                              "evidence": ["src/x.ts:3"],
                              "repro": "npm test → FAIL tail...",
                              "rationale": "why + fix"}],
                "investigated_false_positives": [],
                "environmental_failures": []}

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-qa-verdict.schema.json", self._verdict()), [])

    def test_repro_is_mandatory(self):
        v = self._verdict()
        del v["findings"][0]["repro"]
        self.assertTrue(_errors("flow-qa-verdict.schema.json", v))

    def test_false_positive_entries_need_both_fields(self):
        v = self._verdict()
        v["investigated_false_positives"] = [{"claim": "c"}]
        self.assertTrue(_errors("flow-qa-verdict.schema.json", v))


class TriageVerdictTests(unittest.TestCase):
    def _verdict(self):
        return {"schema": "flow-triage-verdict@1", "round": 1,
                "dispositions": [
                    {"finding_id": "QA-1", "disposition": "accepted"},
                    {"finding_id": "QA-2", "disposition": "rejected",
                     "rationale": "works as designed because ..."}],
                "commit_ref": "b" * 40}

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-triage-verdict.schema.json", self._verdict()), [])

    def test_rejected_without_rationale_invalid(self):
        v = self._verdict()
        del v["dispositions"][1]["rationale"]
        self.assertTrue(_errors("flow-triage-verdict.schema.json", v))

    def test_all_rejected_null_commit_ok(self):
        v = self._verdict()
        v["dispositions"] = [{"finding_id": "QA-1", "disposition": "rejected",
                              "rationale": "r"}]
        v["commit_ref"] = None
        self.assertEqual(_errors("flow-triage-verdict.schema.json", v), [])


class RoundLedgerTests(unittest.TestCase):
    def test_happy_path_valid(self):
        ledger = {
            "schema": "flow-round-ledger@1", "flow_id": "flow-001",
            "rounds": [{"round": 1, "phase": "qa",
                        "findings": [{"id": "QA-1", "severity": "P0",
                                      "status": "open", "first_seen_round": 1}],
                        "derived_blocking_count": 1,
                        "reported_blocking_count": 1}],
            "scope_manifest": {"plan_sha256": SHA, "do_not_touch": ["src/**"]},
            "env_fixtures": [{"id": "db", "note": "use the seeded sqlite file"}]}
        self.assertEqual(_errors("flow-round-ledger.schema.json", ledger), [])

    def test_finding_status_machine_pinned(self):
        schema = _load("flow-round-ledger.schema.json")
        enum = (schema["properties"]["rounds"]["items"]["properties"]["findings"]
                ["items"]["properties"]["status"]["enum"])
        self.assertEqual(enum, ["open", "fixed", "rejected", "contested", "resolved"])

    def test_derived_count_is_required(self):
        ledger = {"schema": "flow-round-ledger@1", "flow_id": "f",
                  "rounds": [{"round": 1, "phase": "qa", "findings": [],
                              "reported_blocking_count": 0}]}
        self.assertTrue(_errors("flow-round-ledger.schema.json", ledger))


class PlanSignoffTests(unittest.TestCase):
    def _signoff(self):
        return {"schema": "flow-plan-signoff@1", "flow_id": "flow-001",
                "base": {"plan_doc_sha256": SHA,
                         "requirement_snapshot_sha256": SHA,
                         "charter_hash": SHA,
                         "effective_skill_hash_by_role": {
                             "flow_deliver": SHA, "flow_qa": SHA}},
                "signed_scope_hash": SHA, "signer": "human", "signed_at": "t",
                "deltas": []}

    def test_happy_path_valid(self):
        self.assertEqual(_errors("flow-plan-signoff.schema.json", self._signoff()), [])

    def test_per_role_skill_hashes_required(self):
        s = self._signoff()
        del s["base"]["effective_skill_hash_by_role"]["flow_qa"]
        self.assertTrue(_errors("flow-plan-signoff.schema.json", s))

    def test_qa_grant_role_key_rejected(self):
        # QA never receives plan-requested skill grants (independence): the
        # per-role hash map only admits flow_plan/flow_deliver/flow_qa keys.
        s = self._signoff()
        s["base"]["effective_skill_hash_by_role"]["dev"] = SHA
        self.assertTrue(_errors("flow-plan-signoff.schema.json", s))

    def test_delta_chain_entry_shape(self):
        s = self._signoff()
        s["deltas"] = [{"prev_digest": SHA, "digest": SHA,
                        "kind": "allowlist_extension",
                        "content": {"write_allowlist": ["e2e/**", "new/**"]},
                        "signer": "human", "signed_at": "t"}]
        self.assertEqual(_errors("flow-plan-signoff.schema.json", s), [])
        del s["deltas"][0]["prev_digest"]
        self.assertTrue(_errors("flow-plan-signoff.schema.json", s))


class CheckpointDecisionTests(unittest.TestCase):
    def _decision(self, checkpoint_id, action):
        return {"schema": "flow-checkpoint-decision@1", "flow_id": "flow-001",
                "checkpoint_id": checkpoint_id, "checkpoint_digest": SHA,
                "decision_digest": SHA, "action": action,
                "signer": "human", "signed_at": "t"}

    def _ship_action(self):
        return {"kind": "ship", "effective_signoff_digest": SHA,
                "final_head": {"oid": OID, "ref": "refs/heads/feat-x"},
                "plan_sha": SHA, "ledger_digest": SHA, "results_sha": SHA}

    def test_ship_happy_path_valid(self):
        d = self._decision("flow_ship_signoff", self._ship_action())
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", d), [])

    def test_ship_requires_every_binding_field(self):
        for field in ("effective_signoff_digest", "final_head", "plan_sha",
                      "ledger_digest", "results_sha"):
            action = self._ship_action()
            del action[field]
            d = self._decision("flow_ship_signoff", action)
            self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d),
                            f"ship without {field} must be invalid")

    def test_final_head_needs_oid_and_ref(self):
        action = self._ship_action()
        del action["final_head"]["ref"]  # OID-only binding is spoofable (R3 P0-2)
        d = self._decision("flow_ship_signoff", action)
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_ship_action_rejected_on_other_checkpoints(self):
        d = self._decision("mission_start", self._ship_action())
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_revert_requires_target_fingerprint(self):
        d = self._decision("qa_allowlist_violation",
                           {"kind": "revert_and_resume",
                            "target_fingerprint": _fingerprint()})
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", d), [])
        del d["action"]["target_fingerprint"]
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_allowlist_variant_requires_delta_content(self):
        d = self._decision("qa_allowlist_violation",
                           {"kind": "extend_allowlist",
                            "allowlist_delta": ["docs/qa-reports/**"],
                            "rationale": "QA needs a report dir"})
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", d), [])
        del d["action"]["allowlist_delta"]
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_arbitrate_only_on_deadlock(self):
        action = {"kind": "arbitrate",
                  "resolutions": [{"finding_id": "QA-1",
                                   "resolution": "fix_required",
                                   "rationale": "r"}]}
        ok = self._decision("qa_triage_deadlock", action)
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", ok), [])
        wrong = self._decision("flow_ship_signoff", action)
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", wrong))

    def test_grant_rounds_needs_written_rationale(self):
        d = self._decision("qa_round_cap_exceeded",
                           {"kind": "grant_rounds", "additional_rounds": 1,
                            "rationale": "one env-fix round"})
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", d), [])
        del d["action"]["rationale"]
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_unknown_checkpoint_id_rejected(self):
        d = self._decision("made_up_gate", {"kind": "proceed"})
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))

    def test_abort_requires_rationale(self):
        d = self._decision("mission_start", {"kind": "abort"})
        self.assertTrue(_errors("flow-checkpoint-decision.schema.json", d))
        d["action"]["rationale"] = "not now"
        self.assertEqual(_errors("flow-checkpoint-decision.schema.json", d), [])


if __name__ == "__main__":
    unittest.main()
