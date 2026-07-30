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
for _p in (_VALIDATORS_DIR, os.path.join(_ENGINE_KIT_DIR, "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from jsonschema import Draft202012Validator  # noqa: E402

import project_schema  # noqa: E402  (engine-kit/tools — annotation stripper)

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

    def _journal_decision(self):
        """A well-formed embedded checkpoint decision for journal entries."""
        return {"schema": "flow-checkpoint-decision@1", "flow_id": "flow-001",
                "checkpoint_id": "flow_ship_signoff", "checkpoint_digest": SHA,
                "decision_digest": SHA, "action": {"kind": "no_ship",
                                                   "rationale": "r"},
                "signer": "human", "signed_at": "t"}

    def _journal_entry(self, **over):
        entry = {"decision_digest": SHA, "checkpoint_id": "flow_ship_signoff",
                 "checkpoint_digest": SHA, "phase": "validated",
                 "decision": self._journal_decision()}
        entry.update(over)
        return entry

    def test_decision_journal_phase_enum(self):
        s = self._state()
        s["decision_journal"] = [self._journal_entry(phase="half-applied")]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_well_formed_journal_entry_valid(self):
        s = self._state()
        s["decision_journal"] = [self._journal_entry()]
        self.assertEqual(_errors("flow-state.schema.json", s), [])

    # ---- Codex G1-R1 P0-3: corrupt journals are schema-rejected ------------
    def test_empty_decision_in_journal_rejected(self):
        s = self._state()
        s["decision_journal"] = [self._journal_entry(decision={})]
        self.assertTrue(_errors("flow-state.schema.json", s),
                        "a validated journal entry with decision:{} is corrupt")

    def test_journal_decision_missing_action_kind_rejected(self):
        s = self._state()
        d = self._journal_decision()
        d["action"] = {}
        s["decision_journal"] = [self._journal_entry(decision=d)]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_journal_decision_unknown_action_kind_rejected(self):
        s = self._state()
        d = self._journal_decision()
        d["action"] = {"kind": "made_up"}
        s["decision_journal"] = [self._journal_entry(decision=d)]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def _effect(self, **over):
        e = {"idempotency_key": "k1", "action_kind": "revert",
             "payload": {}, "pre_fingerprint": _fingerprint(),
             "status": "intent", "post_fingerprint": None}
        e.update(over)
        return e

    def test_done_effect_without_post_fingerprint_rejected(self):
        s = self._state()
        eff = self._effect(status="done")
        del eff["post_fingerprint"]
        s["decision_journal"] = [self._journal_entry(effect_journal=[eff])]
        self.assertTrue(_errors("flow-state.schema.json", s),
                        "a done effect must carry its verified post fingerprint")

    def test_done_effect_with_null_post_fingerprint_rejected(self):
        s = self._state()
        eff = self._effect(status="done", post_fingerprint=None)
        s["decision_journal"] = [self._journal_entry(effect_journal=[eff])]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_intent_effect_null_post_fingerprint_ok_and_done_complete_ok(self):
        s = self._state()
        s["decision_journal"] = [self._journal_entry(effect_journal=[
            self._effect(),
            self._effect(idempotency_key="k2", status="done",
                         post_fingerprint=_fingerprint())])]
        self.assertEqual(_errors("flow-state.schema.json", s), [])

    # ---- Cluster C: engine_effects (the engine-initiated effect journal) ----
    def test_engine_effects_accepts_effect_entries_same_discipline(self):
        s = self._state()
        s["engine_effects"] = [
            self._effect(action_kind="plan_audit_commit"),
            self._effect(idempotency_key="k2",
                         action_kind="plan_audit_commit", status="done",
                         post_fingerprint=_fingerprint())]
        self.assertEqual(_errors("flow-state.schema.json", s), [])
        # The done-requires-post-fingerprint discipline applies here too.
        s["engine_effects"] = [self._effect(status="done",
                                            post_fingerprint=None)]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_engine_effects_absent_is_valid(self):
        self.assertEqual(_errors("flow-state.schema.json", self._state()), [])

    @staticmethod
    def _canonicalize(subtree) -> str:
        # Machine-shape identity: annotations (title/description/$comment/
        # examples) stripped in schema position, then key-sorted JSON.
        return json.dumps(project_schema.strip_annotations(subtree),
                          sort_keys=True)

    def test_embedded_decision_full_structural_equality(self):
        # DRIFT GUARD (Codex G1-R1 P0-3 + G1-R2 P0-2): the flow-state
        # $defs.checkpoint_decision embed carries the FULL canonical shape —
        # required set, closed enums, the discriminated per-kind action oneOf
        # AND the checkpoint→allowed-kind allOf bindings — asserted by
        # canonicalized structural EQUALITY of the operative subtrees (never
        # property/enum-set sampling). The repo's schema loading has no
        # cross-file $ref, so mirroring + this guard is the lockstep mechanism.
        state = _load("flow-state.schema.json")
        canon = _load("flow-checkpoint-decision.schema.json")
        embed = state["$defs"]["checkpoint_decision"]
        for key in ("type", "required", "additionalProperties", "properties",
                    "allOf"):
            self.assertEqual(
                self._canonicalize(embed[key]), self._canonicalize(canon[key]),
                f"embedded decision {key!r} drifted from the canonical schema")
        # Every referenced $def (the act_* variants + the digest/fingerprint
        # shapes) must be machine-identical in both files.
        canon_act = sorted(k for k in canon["$defs"] if k.startswith("act_"))
        state_act = sorted(k for k in state["$defs"] if k.startswith("act_"))
        self.assertEqual(canon_act, state_act)
        for name in canon_act + ["sha256", "workspace_fingerprint"]:
            self.assertEqual(
                self._canonicalize(state["$defs"][name]),
                self._canonicalize(canon["$defs"][name]),
                f"$defs.{name} drifted between flow-state and the canonical")

    def _embed_validator(self) -> Draft202012Validator:
        state = _load("flow-state.schema.json")
        return Draft202012Validator(
            {"$schema": state["$schema"],
             "$ref": "#/$defs/checkpoint_decision", "$defs": state["$defs"]})

    def _decision_fixtures(self):
        """A shared decision fixture sweep: (label, decision, valid?)."""
        ship = {"schema": "flow-checkpoint-decision@1", "flow_id": "flow-001",
                "checkpoint_id": "flow_ship_signoff", "checkpoint_digest": SHA,
                "decision_digest": SHA,
                "action": {"kind": "ship", "effective_signoff_digest": SHA,
                           "final_head": {"oid": OID, "ref": "refs/heads/x"},
                           "plan_sha": SHA, "ledger_digest": SHA,
                           "results_sha": SHA},
                "signer": "human", "signed_at": "t"}
        def variant(checkpoint_id=None, action=None, drop=None, extra=None):
            d = json.loads(json.dumps(ship))
            if checkpoint_id:
                d["checkpoint_id"] = checkpoint_id
            if action is not None:
                d["action"] = action
            if drop:
                del d["action"][drop]
            if extra:
                d["action"][extra] = "x"
            return d
        return [
            ("valid ship", ship, True),
            ("valid no_ship", variant(action={"kind": "no_ship",
                                              "rationale": "r"}), True),
            ("valid arbitrate", variant(
                checkpoint_id="qa_triage_deadlock",
                action={"kind": "arbitrate",
                        "resolutions": [{"finding_id": "QA-1",
                                         "resolution": "fix_required",
                                         "rationale": "r"}]}), True),
            ("valid proceed", variant(checkpoint_id="mission_start",
                                      action={"kind": "proceed"}), True),
            ("ship missing binding", variant(drop="plan_sha"), False),
            ("bare ship kind", variant(action={"kind": "ship"}), False),
            ("invalid pair", variant(checkpoint_id="mission_start"), False),
            ("no_ship on mission_start", variant(
                checkpoint_id="mission_start",
                action={"kind": "no_ship", "rationale": "r"}), False),
            ("extra action property", variant(extra="bogus"), False),
            ("unknown kind", variant(action={"kind": "made_up"}), False),
            ("empty action", variant(action={}), False),
            ("unknown checkpoint", variant(checkpoint_id="made_up_gate"), False),
        ]

    def test_embed_and_canonical_accept_identically(self):
        # ACCEPTANCE EQUIVALENCE (G1-R2 P0-2): drive BOTH validators over the
        # same fixture sweep — a decision is valid under the canonical schema
        # iff it is valid under the flow-state embed.
        canon_v = _validator("flow-checkpoint-decision.schema.json")
        embed_v = self._embed_validator()
        for label, decision, want_valid in self._decision_fixtures():
            canon_ok = not list(canon_v.iter_errors(decision))
            embed_ok = not list(embed_v.iter_errors(decision))
            self.assertEqual(canon_ok, embed_ok,
                             f"{label}: canonical={canon_ok} embed={embed_ok}")
            self.assertEqual(canon_ok, want_valid, f"{label}: expected "
                             f"valid={want_valid}, canonical says {canon_ok}")

    def test_journal_rejects_ship_without_bindings(self):
        # G1-R2 P0-2 negative: flow_ship_signoff + bare {"kind":"ship"} in a
        # JOURNAL entry must fail (the per-kind oneOf variant requires the
        # signed binding fields inside the embed too).
        s = self._state()
        d = self._journal_decision()
        d["action"] = {"kind": "ship"}
        s["decision_journal"] = [self._journal_entry(decision=d)]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_journal_rejects_invalid_checkpoint_action_pair(self):
        s = self._state()
        d = self._journal_decision()
        d["checkpoint_id"] = "mission_start"  # no_ship is not allowed there
        s["decision_journal"] = [self._journal_entry(
            checkpoint_id="mission_start", decision=d)]
        self.assertTrue(_errors("flow-state.schema.json", s))

    def test_journal_rejects_extra_action_properties(self):
        s = self._state()
        d = self._journal_decision()
        d["action"]["bogus"] = "x"  # act variants are closed
        s["decision_journal"] = [self._journal_entry(decision=d)]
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

    # ---- Codex G1-R1 P1-2: e2e_smoke is a root-required, well-shaped field --
    def test_e2e_smoke_omission_rejected(self):
        v = self._verdict()
        del v["e2e_smoke"]
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v),
                        "omitting e2e_smoke silently waives the smoke mandate")

    def test_e2e_smoke_invalid_result_rejected(self):
        v = self._verdict()
        v["e2e_smoke"]["result"] = "maybe"
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v))

    def test_e2e_smoke_performed_without_result_rejected(self):
        v = self._verdict()
        del v["e2e_smoke"]["result"]
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v),
                        "a performed smoke must report pass/fail")

    def test_e2e_smoke_not_performed_needs_no_result(self):
        v = self._verdict()
        v["e2e_smoke"] = {"performed": False,
                          "description": "no runnable UI in this delivery"}
        self.assertEqual(_errors("flow-deliver-verdict.schema.json", v), [])

    # ---- Cluster C: the blocked variant (additive) --------------------------
    def test_blocked_verdict_may_return_empty_commit_refs(self):
        v = self._verdict()
        v["blocked"] = {"reason": "the batch API is unreachable"}
        v["commit_refs"] = []
        v["gates"] = []
        self.assertEqual(_errors("flow-deliver-verdict.schema.json", v), [])

    def test_blocked_requires_a_reason(self):
        v = self._verdict()
        v["blocked"] = {}
        self.assertTrue(_errors("flow-deliver-verdict.schema.json", v))

    def test_non_blocked_empty_commit_refs_still_rejected(self):
        # the pre-Cluster-C guarantee is unchanged for non-blocked verdicts
        # (test_commit_refs_required_nonempty covers the same path).
        v = self._verdict()
        v["commit_refs"] = []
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

    # ---- Codex G1-R1 P1-1: per-kind discriminated delta authority payloads --
    def _delta(self, kind, content):
        return {"prev_digest": SHA, "digest": SHA, "kind": kind,
                "content": content, "signer": "human", "signed_at": "t"}

    def _with_delta(self, kind, content):
        s = self._signoff()
        s["deltas"] = [self._delta(kind, content)]
        return s

    def test_allowlist_extension_requires_full_effective_allowlist(self):
        # Empty / addition-only-shaped content is rejected: the delta must carry
        # the COMPLETE post-change authority (it enters the freshness basis).
        self.assertTrue(_errors("flow-plan-signoff.schema.json",
                                self._with_delta("allowlist_extension", {})))
        self.assertTrue(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("allowlist_extension", {"write_allowlist": []})))
        self.assertEqual(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("allowlist_extension",
                             {"write_allowlist": ["e2e/**", "docs/qa/**"]})), [])

    def test_wrong_kind_content_rejected(self):
        # allowlist_extension carrying only a scope payload (and vice versa).
        self.assertTrue(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("allowlist_extension",
                             {"do_not_touch": ["src/**"]})))
        self.assertTrue(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("scope_amendment",
                             {"write_allowlist": ["e2e/**"]})))

    def test_scope_amendment_requires_full_do_not_touch(self):
        self.assertTrue(_errors("flow-plan-signoff.schema.json",
                                self._with_delta("scope_amendment", {})))
        self.assertEqual(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("scope_amendment", {"do_not_touch": []})), [])

    def test_per_kind_content_closed_to_required_fields(self):
        # Codex G1-R2 P1-1: each per-kind content is additionalProperties:false
        # — the REQUIRED field PLUS a wrong-kind/arbitrary extra must fail, for
        # all three kinds.
        cases = (
            ("allowlist_extension",
             {"write_allowlist": ["e2e/**"], "do_not_touch": ["src/**"]}),
            ("allowlist_extension",
             {"write_allowlist": ["e2e/**"], "note": "extra"}),
            ("scope_amendment",
             {"do_not_touch": ["src/**"], "write_allowlist": ["e2e/**"]}),
            ("scope_amendment",
             {"do_not_touch": ["src/**"], "anything": 1}),
            ("skill_grant",
             {"effective_skill_hash_by_role": {"flow_deliver": SHA,
                                               "flow_qa": SHA},
              "write_allowlist": ["e2e/**"]}),
            ("skill_grant",
             {"effective_skill_hash_by_role": {"flow_deliver": SHA,
                                               "flow_qa": SHA},
              "extra": "x"}),
        )
        for kind, content in cases:
            errs = _errors("flow-plan-signoff.schema.json",
                           self._with_delta(kind, content))
            self.assertTrue(errs, f"{kind} content with extras {sorted(content)} "
                                  f"must be rejected (closed per-kind shape)")

    def test_skill_grant_requires_full_per_role_hash_map(self):
        self.assertTrue(_errors("flow-plan-signoff.schema.json",
                                self._with_delta("skill_grant", {})))
        self.assertTrue(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("skill_grant",
                             {"effective_skill_hash_by_role": {
                                 "flow_deliver": SHA}})))  # missing flow_qa
        self.assertEqual(_errors(
            "flow-plan-signoff.schema.json",
            self._with_delta("skill_grant",
                             {"effective_skill_hash_by_role": {
                                 "flow_plan": SHA, "flow_deliver": SHA,
                                 "flow_qa": SHA}})), [])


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
