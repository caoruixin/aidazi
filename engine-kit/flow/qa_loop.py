#!/usr/bin/env python3
"""flow.qa_loop — the Cluster D QA↔triage loop + ship signoff
(flow-orchestration PLAN §4.2 qa_pending / triage_fix_pending /
ship_signoff_pending; §4.4 QA 写清单 + 签署 delta 链 + ship binding; §5.2
qa_triage_deadlock / qa_round_cap_exceeded / flow_ship_signoff;
flow-loop.md §4.3 #7/#8/#9 + qa_allowlist_violation).

Plugs into the Cluster A chassis EXCLUSIVELY through the registration APIs
(``wire(engine)``): three state handlers, the grant_rounds / arbitrate /
extend_allowlist / ship / no_ship appliers (plus a quarantine-aware
``revert_and_resume`` wrapper over the chassis applier), the REAL git
``revert_and_resume`` effect executor, the ``extend_allowlist`` signoff-delta
effect executor, and the kind-specific PRE-JOURNAL decision validators (ship
five-binding verification, arbitrate coverage, allowlist-delta completeness,
revert-target sanity — a refusal must never poison the journal).

The QA loop contract (PLAN §4.2):

- ``state.qa_round`` is the COMMITTED round counter (it moves atomically with
  each fold persist); ledger qa rounds past it are an uncommitted fold from a
  crashed step and are rewound before the re-run re-folds (plan_loop idiom).
- qa_pending: freshness → HEAD==round-baseline (pre-spawn) → spawn qa →
  HEAD==round-baseline AGAIN before consuming (R2 P0-1 reset-bypass fix) →
  allowlist gate (violation ⇒ verdict QUARANTINED + qa_allowlist_violation
  checkpoint; extend_allowlist re-runs the guard and a clean re-run RELEASES
  the quarantined verdict without a re-spawn; revert_and_resume discards it
  and the round re-runs) → evidence manifest → ledger fold
  (close_unraised=False — only an accepted triage/arbitration closes a QA
  finding) with the derived-vs-reported blocking gate → decide: contested ⇒
  qa_triage_deadlock; open blocking 0 ⇒ ship_signoff_pending; qa_round ≥ cap
  ⇒ qa_round_cap_exceeded (EXPLICIT boundary — round-3-clean ships,
  round-3-FAIL fires); dry-stop (no new finding keys while blocking persists)
  ⇒ qa_triage_deadlock; else triage_fix_pending.
- triage_fix_pending: freshness → spawn deliver in TRIAGE mode
  (``prompts.project_triage_prompt`` — its own projection, NOT a
  qa_round_context overlay, because the triage output contract is the
  flow-triage-verdict schema) → dispositions applied fail-closed (unknown id
  / missing open-blocking disposition / human-owned contested|resolved
  overwrite / commit-ref dishonesty all gate-fail) → scope 闸 per-operation
  AND cumulative (R2 P0-3) → triage eval gate (Cluster C's
  ``DeliverStep._run_eval_gate``, one ROUND-SCOPED retry latched in
  state.qa_loop so a crash can never mint a second retry and each round gets
  its own) → clean-tree gate → next round baseline refresh → qa_pending.
- ship_signoff_pending: freshness → RESULTS.md (regression matrix / round
  arithmetic / environmental failures / cumulative diff summary) →
  flow_ship_signoff checkpoint rc10. ``--sign-ship`` authors the ship-variant
  flow-checkpoint-decision from LIVE state (all five bindings); ingestion
  re-verifies the bindings pre-journal — an appended signoff delta after
  authoring moves the chain head and the stale decision is REFUSED (replay
  test, R3 P0-3).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from typing import Any, Optional, Sequence

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
_AUDIT_DIR = os.path.join(_ENGINE_KIT_DIR, "audit")
for _p in (_ENGINE_KIT_DIR, _AUDIT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log as audit  # noqa: E402
from orchestrator import e2e_stage  # noqa: E402  (pure hash helpers only)

try:
    from . import allowlist, prompts, scope_guard, signoff  # noqa: E402
    from .deliver import DeliverStep  # noqa: E402
    from .engine import (  # noqa: E402
        EXIT_PAUSED, FlowEngine, compute_decision_digest, validate_against)
    from .ledger import (  # noqa: E402
        LEDGER_FILENAME, PHASE_QA, STATUS_CONTESTED, STATUS_FIXED,
        STATUS_OPEN, STATUS_REJECTED, STATUS_RESOLVED, RoundLedger,
        verdict_sha256)
    from .state import (  # noqa: E402
        DETACHED, PHASE_VALIDATED, ROLE_QA, ROLE_TRIAGE, STATE_DONE,
        STATE_HALTED, STATE_QA_PENDING, STATE_SHIP_SIGNOFF_PENDING,
        STATE_TRIAGE_FIX_PENDING, FlowHardFail, WorkspaceFingerprint,
        workspace_fingerprint, worktree_status)
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    import allowlist  # noqa: E402
    import prompts  # noqa: E402
    import scope_guard  # noqa: E402
    import signoff  # noqa: E402
    from deliver import DeliverStep  # noqa: E402
    from engine import (  # noqa: E402
        EXIT_PAUSED, FlowEngine, compute_decision_digest, validate_against)
    from ledger import (  # noqa: E402
        LEDGER_FILENAME, PHASE_QA, STATUS_CONTESTED, STATUS_FIXED,
        STATUS_OPEN, STATUS_REJECTED, STATUS_RESOLVED, RoundLedger,
        verdict_sha256)
    from state import (  # noqa: E402
        DETACHED, PHASE_VALIDATED, ROLE_QA, ROLE_TRIAGE, STATE_DONE,
        STATE_HALTED, STATE_QA_PENDING, STATE_SHIP_SIGNOFF_PENDING,
        STATE_TRIAGE_FIX_PENDING, FlowHardFail, WorkspaceFingerprint,
        workspace_fingerprint, worktree_status)

CHECKPOINT_QA_ALLOWLIST_VIOLATION = "qa_allowlist_violation"
CHECKPOINT_QA_TRIAGE_DEADLOCK = "qa_triage_deadlock"
CHECKPOINT_QA_ROUND_CAP_EXCEEDED = "qa_round_cap_exceeded"
CHECKPOINT_FLOW_SHIP_SIGNOFF = "flow_ship_signoff"

#: QA dry-stop: consecutive FAIL rounds with no NEW finding key while open
#: blocking persists (same threshold semantics as the plan loop /
#: loop_controller — a single fix-failed re-raise round is normal iteration,
#: not yet a deadlock).
QA_DRY_STOP_THRESHOLD = 2
#: charter tooling.qa.loop.max_rounds fallback (schema range 1..3).
DEFAULT_QA_MAX_ROUNDS = 3
#: env-fixture id prefix for QA-declared environmental failures folded into
#: the ledger (carried into later rounds + the RESULTS.md section).
ENV_FIXTURE_PREFIX = "qa-env-"
#: The ship summary sidecar, next to the signed PLAN (PLAN §4.4 sidecar).
RESULTS_FILENAME = "RESULTS.md"

_SHIP_BINDING_KEYS = ("effective_signoff_digest", "final_head", "plan_sha",
                      "ledger_digest", "results_sha")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# Live ship bindings (shared by the ship_signoff handler, the ship decision
# validator, and --sign-ship generation — ONE recompute authority).
# --------------------------------------------------------------------------- #
def results_path(engine: Any) -> str:
    rel = os.path.dirname(str((engine.state.plan_doc or {}).get("path") or ""))
    if not rel:
        raise FlowHardFail("no PLAN document recorded in state — the ship "
                           "summary has no plan-dir sidecar home (fail-closed)")
    return os.path.join(engine.repo_dir, rel, RESULTS_FILENAME)


def assert_ship_worktree_clean(engine: Any) -> None:
    """Verification D-P2-2: the five ship bindings see only HEAD/PLAN/
    ledger/RESULTS — an uncommitted TRACKED edit made between the rc10
    pause and the signing act is invisible to all of them. Signing therefore
    requires a worktree clean except (a) QA's allowlisted evidence
    artifacts (the same exemption as the round-baseline gate) and (b) the
    engine's own RESULTS.md sidecar. Anything else ⇒ refusal telling the
    human to commit or revert first."""
    try:
        from . import allowlist as _allowlist  # noqa: E402
    except ImportError:  # pragma: no cover - script execution
        import allowlist as _allowlist  # noqa: E402
    from quickfix.globmatch import matches_any  # noqa: E402 - safe subset
    exempt = _allowlist.compile_allowlist(
        list(_allowlist.effective_write_allowlist(engine))
        + [_allowlist.qa_report_glob(engine)])
    results_rel = os.path.relpath(results_path(engine),
                                  engine.repo_dir).replace(os.sep, "/")
    dirty = sorted({p for _s, p in worktree_status(engine.repo_dir)
                    if p != results_rel and not matches_any(p, exempt)})
    if dirty:
        shown = ", ".join(dirty[:20])
        if len(dirty) > 20:
            shown += f" (+{len(dirty) - 20} more)"
        raise FlowHardFail(
            f"ship signing refused: the worktree carries uncommitted "
            f"non-QA change(s) INVISIBLE to the five ship bindings: {shown} "
            f"— commit or revert them first, then sign at the ship gate "
            f"(fail-closed)")


def live_ship_bindings(engine: Any) -> tuple[dict, list[str]]:
    """Recompute the five ship bindings LIVE. Returns (bindings, problems) —
    any non-recomputable input is a problem and the caller fails closed."""
    st = engine.state
    problems: list[str] = []
    bindings: dict = {}
    try:
        doc = signoff.load_signoff(engine)
        chain_problem = signoff.verify_chain(doc)
        if chain_problem is not None:
            problems.append(chain_problem)
        else:
            bindings["effective_signoff_digest"] = signoff.effective_digest(doc)
    except FlowHardFail as exc:
        problems.append(f"signoff document unusable: {exc.reason}")
    try:
        fp = workspace_fingerprint(engine.repo_dir)  # strict: detached refused
        bindings["final_head"] = {"oid": fp.head_oid, "ref": fp.symbolic_ref}
    except FlowHardFail as exc:
        problems.append(f"final head not bindable: {exc.reason}")
    plan_rel = (st.plan_doc or {}).get("path")
    plan_abs = os.path.join(engine.repo_dir, plan_rel) if plan_rel else ""
    if not plan_rel or not os.path.isfile(plan_abs):
        problems.append("PLAN document missing from the repo")
    else:
        with open(plan_abs, "rb") as fh:
            bindings["plan_sha"] = _sha256_bytes(fh.read())
    ledger_file = os.path.join(engine.run_dir, LEDGER_FILENAME)
    if not os.path.isfile(ledger_file):
        problems.append("round ledger missing from the run home")
    else:
        led = RoundLedger.load(
            ledger_file, schema=(engine.schemas or {}).get("round_ledger"))
        bindings["ledger_digest"] = led.digest()
    try:
        rp = results_path(engine)
    except FlowHardFail as exc:
        problems.append(exc.reason)
        rp = ""
    if rp and os.path.isfile(rp):
        with open(rp, "rb") as fh:
            bindings["results_sha"] = _sha256_bytes(fh.read())
    elif rp:
        problems.append(f"{RESULTS_FILENAME} not found (drive the flow to the "
                        f"ship gate first)")
    return bindings, problems


def render_reverify_context(led: RoundLedger, round_n: int) -> str:
    """The round-≥2 re-verification projection: prior findings + fixes
    applied + rejection rationales + 重点复核 focus (what a human used to
    re-paste every round). Deterministic — golden-tested."""
    current = sorted(led.current_findings(PHASE_QA).values(),
                     key=lambda f: (f.first_seen_round, f.id))
    lines = [f"## Re-verification context (QA round {round_n})", ""]
    lines.append(led.render_for_prompt(PHASE_QA).rstrip())
    focus = [f for f in current if f.status == STATUS_FIXED]
    rejected = [f for f in current if f.status == STATUS_REJECTED]
    resolved = [f for f in current if f.status == STATUS_RESOLVED]
    lines.append("")
    lines.append("### 重点复核 (focus of this round)")
    if focus:
        for f in focus:
            commit = f" (fix commit `{f.commit_ref}`)" if f.commit_ref else ""
            lines.append(f"- {f.id} [{f.severity}] was FIXED{commit} — "
                         f"re-verify the fix REALLY closes it before you "
                         f"drop it.")
    else:
        lines.append("- (no fixes to re-verify this round)")
    if rejected:
        lines.append("")
        lines.append("### Rejected findings (written rationale on record)")
        for f in rejected:
            lines.append(f"- {f.id} [{f.severity}] rejected: "
                         f"{f.rationale or '(no rationale recorded)'} — "
                         f"re-raise ONLY if you still disagree; a re-raise "
                         f"escalates to human arbitration.")
    if resolved:
        lines.append("")
        lines.append("### Human-arbitrated (closed — do not re-raise)")
        for f in resolved:
            lines.append(f"- {f.id} [{f.severity}] resolved: "
                         f"{f.rationale or '(rationale on record)'}")
    return "\n".join(lines) + "\n"


def sign_ship(engine: Any, *, signer: str) -> tuple[dict, str]:
    """Author the ship-variant flow-checkpoint-decision from LIVE state (CLI
    ``--sign-ship``): computes all five bindings, binds the LIVE
    flow_ship_signoff pause instance, writes the decision file under
    ``checkpoints/`` and returns ``(decision, path)`` for ingestion. REFUSES
    off-gate (the flow must be halted at flow_ship_signoff) and refuses a
    stale/unsigned plan signoff."""
    if engine.state is None:
        engine._resume_preflight()
    st = engine.state
    if not signer or not str(signer).strip():
        raise FlowHardFail("--sign-ship requires a non-empty signer")
    halt = st.halt or {}
    if not (st.state == STATE_HALTED
            and halt.get("checkpoint_id") == CHECKPOINT_FLOW_SHIP_SIGNOFF):
        raise FlowHardFail(
            f"--sign-ship refused: the flow is at state {st.state!r}"
            + (f" (checkpoint {halt.get('checkpoint_id')!r})"
               if halt else "")
            + " — ship signoff is only valid at the flow_ship_signoff gate")
    status, reasons = signoff.plan_signoff_status(engine)
    if status != signoff.STATUS_SIGNED:
        raise FlowHardFail(
            f"--sign-ship refused: plan signoff is {status} "
            f"({'; '.join(reasons)})")
    assert_ship_worktree_clean(engine)  # D-P2-2: no invisible tracked edits
    bindings, problems = live_ship_bindings(engine)
    if problems:
        raise FlowHardFail("--sign-ship refused: " + "; ".join(problems))
    decision = {
        "schema": "flow-checkpoint-decision@1",
        "flow_id": engine.flow_id,
        "checkpoint_id": CHECKPOINT_FLOW_SHIP_SIGNOFF,
        "checkpoint_digest": str(halt.get("checkpoint_digest")),
        "action": {"kind": "ship", **bindings},
        "signer": str(signer),
        "signed_at": engine.clock(),
    }
    decision["decision_digest"] = compute_decision_digest(decision)
    err = validate_against(decision, engine.schemas["checkpoint_decision"])
    if err is not None:  # pragma: no cover - authoring bug guard
        raise FlowHardFail(f"--sign-ship authored an invalid decision: {err}")
    os.makedirs(engine.checkpoints_dir, exist_ok=True)
    path = os.path.join(
        engine.checkpoints_dir,
        f"ship-decision-{decision['decision_digest'][:12]}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(decision, fh, indent=2, sort_keys=True)
    return decision, path


class QALoop:
    """The Cluster D handler bundle for one FlowEngine instance."""

    def __init__(self, engine: FlowEngine):
        self.engine = engine
        #: Cluster C's step bundle, reused ONLY for its engine-scoped plumbing
        #: (_run_eval_gate — same evidence shape + audit event; _git).
        self._deliver = DeliverStep(engine)

    # ------------------------------------------------------------------ #
    # Shared plumbing.
    # ------------------------------------------------------------------ #
    def ledger_path(self) -> str:
        return os.path.join(self.engine.run_dir, LEDGER_FILENAME)

    def load_ledger(self) -> RoundLedger:
        return RoundLedger.load_or_create(
            self.ledger_path(), self.engine.flow_id,
            schema=(self.engine.schemas or {}).get("round_ledger"))

    def save_ledger(self, led: RoundLedger) -> None:
        led.save(self.ledger_path(),
                 schema=(self.engine.schemas or {}).get("round_ledger"))

    def qa_state(self) -> dict:
        st = self.engine.state
        if st.qa_loop is None:
            st.qa_loop = {"rounds_since_new_finding": 0, "granted_rounds": 0}
        return st.qa_loop

    def _qa_cfg(self) -> dict:
        return ((self.engine.charter.get("tooling") or {}).get("qa")) or {}

    def round_cap(self) -> int:
        raw = ((self._qa_cfg().get("loop")) or {}).get("max_rounds")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            cap = DEFAULT_QA_MAX_ROUNDS
        else:
            cap = raw
        return cap + int(self.qa_state().get("granted_rounds", 0))

    def _scope_envelope(self, led: RoundLedger) -> tuple[list[str], list, Any]:
        """(patterns, compiled do_not_touch, protected) for the triage scope
        gates — fail-closed BEFORE any spawn."""
        manifest = led.scope_manifest or {}
        patterns = [str(x) for x in (manifest.get("do_not_touch") or [])]
        try:
            compiled = scope_guard.compile_do_not_touch(patterns)
            protected = scope_guard.load_flow_protected()
        except FlowHardFail as exc:
            raise self.engine._gate_hard_fail(
                f"triage scope-gate preflight failed: {exc.reason}",
                self.engine.state.state)
        return patterns, compiled, protected

    def _round_file(self, round_n: int, name: str) -> str:
        return os.path.join(allowlist.qa_report_dir(self.engine, round_n),
                            name)

    def _write_round_json(self, round_n: int, name: str,
                          payload: dict) -> tuple[str, str]:
        """Write one deterministic JSON round artifact; returns
        (run-dir-relative path, sha256)."""
        path = self._round_file(round_n, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = json.dumps(payload, indent=2, sort_keys=True,
                          ensure_ascii=False).encode("utf-8")
        with open(path, "wb") as fh:
            fh.write(data)
        return (os.path.relpath(path, self.engine.run_dir),
                _sha256_bytes(data))

    # ------------------------------------------------------------------ #
    # qa_pending — the handler.
    # ------------------------------------------------------------------ #
    def step_qa(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        eng._assert_signoff_fresh()
        qa = self.qa_state()
        round_n = st.qa_round + 1

        led = self.load_ledger()
        dropped = led.truncate_phase_rounds_from(PHASE_QA, round_n)
        if dropped:
            eng._audit("ledger_rewind", {
                "phase": PHASE_QA, "from_round": round_n, "dropped": dropped})
            self.save_ledger(led)

        # Fail-closed PRE-SPAWN: no allowlist ⇒ no QA spawn (PLAN §4.4); an
        # unusable protected baseline must not cost a QA session either.
        try:
            allowlist.effective_write_allowlist(eng)
            allowlist.qa_protected_surfaces(
                eng, [str(g) for g in (self._qa_cfg().get("do_not_touch")
                                       or [])])
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(exc.reason, st.state)
        if st.qa_round_baseline is None:
            raise eng._gate_hard_fail(
                "qa_pending reached without a QA round baseline (chassis "
                "invariant broken; fail-closed)", st.state)
        try:
            allowlist.assert_head_equals_baseline(eng, when="pre-QA-spawn")
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(exc.reason, st.state)

        verdict: Optional[dict] = None
        reconsumed = False
        quar = qa.get("quarantined_verdict")
        if quar is not None:
            stamp_diff = self._quarantine_stamp_diff(quar)
            if int(quar.get("round", -1)) != round_n:
                # A quarantine record for another round is stale bookkeeping
                # (superseded pause) — discard, never consume.
                qa.pop("quarantined_verdict", None)
                eng._audit("qa_quarantine_discarded", {
                    "recorded_round": quar.get("round"),
                    "expected_round": round_n,
                    "reason": "round mismatch"})
                eng._save_state()
            elif stamp_diff is not None:
                # Verification D-P1-2: the workspace-epoch stamp moved — a
                # revert (however it was applied, INCLUDING across a crash
                # where the revert decision landed on the inflight_recovery
                # pause) restored the baseline, so the quarantined verdict's
                # observations are STALE. It is discarded, never laundered
                # back in; the round RE-RUNS with a fresh QA spawn
                # (flow-loop.md §4.3 qa_allowlist_violation).
                qa.pop("quarantined_verdict", None)
                eng._audit("qa_quarantine_discarded", {
                    "recorded_round": quar.get("round"),
                    "expected_round": round_n,
                    "reason": "workspace moved since quarantine "
                              "(stale evidence)",
                    "fingerprint_diff": stamp_diff})
                eng._save_state()
            else:
                verdict = self._load_quarantined(quar)
                reconsumed = True
                eng._audit("qa_quarantine_reconsume", {
                    "round": round_n, "path": quar.get("path")})
        if verdict is None:
            report_dir = allowlist.qa_report_dir(eng, round_n)
            os.makedirs(report_dir, exist_ok=True)
            prompt = self._qa_prompt(led, round_n, report_dir)
            verdict = eng._spawn(ROLE_QA, prompt, "qa")

        # POST-SPAWN, BEFORE consuming the verdict (R2 P0-1): the guard only
        # counts baseline..HEAD commits — a backward reset / amend / detach /
        # same-OID branch switch must be caught HERE, not laundered past it.
        # ONE deliberate routing split: a FORWARD commit (baseline still an
        # ancestor of HEAD on the SAME branch) is a QA-committed write — it
        # falls through to the guard, which flags unexpected_commits and
        # quarantines with the revert_and_resume remedy (a hard-fail retry
        # would just re-assert into the same wall).
        try:
            allowlist.assert_head_equals_baseline(
                eng, when="post-QA-spawn, pre-consume")
        except FlowHardFail as exc:
            if not self._is_forward_commit_of_baseline():
                raise eng._gate_hard_fail(exc.reason, st.state)
        try:
            guard_res = allowlist.check_qa_writes(eng)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(exc.reason, st.state)
        if not guard_res.ok:
            return self._fire_allowlist_violation(round_n, verdict, guard_res)
        if reconsumed:
            qa.pop("quarantined_verdict", None)
            eng._audit("qa_quarantine_released", {"round": round_n})

        # Verdict self-consistency (PLAN §4.4 引擎侧派生计数): the engine
        # derives blocking from findings[]; the self-report and the pass/fail
        # decision must both agree — either mismatch is a gate failure and
        # the round is NEVER folded.
        if int(verdict.get("round", -1)) != round_n:
            raise eng._gate_hard_fail(
                f"qa verdict reports round {verdict.get('round')!r} but the "
                f"engine is at QA round {round_n} (self-report mismatch)",
                st.state)
        findings = list(verdict.get("findings") or [])
        verdict_derived = sum(
            1 for f in findings if f.get("severity") in ("P0", "P1"))
        reported = int(verdict.get("blocking_count", -1))
        if reported != verdict_derived:
            raise eng._gate_hard_fail(
                f"qa round {round_n}: self-reported blocking_count "
                f"{reported} != engine-derived {verdict_derived} (findings "
                f"are the authority; fail-closed)", st.state)
        decision = str(verdict.get("decision"))
        if (decision == "pass") != (verdict_derived == 0):
            raise eng._gate_hard_fail(
                f"qa round {round_n}: decision {decision!r} contradicts the "
                f"engine-derived blocking count {verdict_derived} "
                f"(pass ⟺ 0 P0/P1)", st.state)

        # Evidence: the raw verdict + the report-dir manifest (sha256 per
        # file — e2e_stage.sha256_file / artifact_manifest_hash).
        vpath_rel, vsha = self._write_round_json(round_n, "verdict.json",
                                                 verdict)
        manifest_hash = self._write_evidence_manifest(round_n, verdict)

        entry = led.add_round(
            phase=PHASE_QA, round_number=round_n, findings=findings,
            reported_blocking_count=reported,
            verdict_sha256=verdict_sha256(verdict),
            close_unraised=False)
        for i, envf in enumerate(verdict.get("environmental_failures") or []):
            led.add_env_fixture(
                f"{ENV_FIXTURE_PREFIX}r{round_n}-{i + 1}",
                f"{envf.get('description')} (evidence: {envf.get('evidence')})")
        self.save_ledger(led)

        qa["last_qa_verdict"] = {"path": vpath_rel, "sha256": vsha,
                                 "round": round_n}
        st.qa_round = round_n  # the committed-round counter moves at the fold
        new_keys = led.new_finding_ids(PHASE_QA, round_n)
        if decision != "pass":
            qa["rounds_since_new_finding"] = (
                0 if new_keys
                else int(qa.get("rounds_since_new_finding", 0)) + 1)
        else:
            qa["rounds_since_new_finding"] = 0

        contested = sorted(
            f.id for f in led.current_findings(PHASE_QA).values()
            if f.status == STATUS_CONTESTED)
        open_blocking = led.open_blocking_ids(PHASE_QA)
        eng._audit("qa_round", {
            "round": round_n,
            "decision": decision,
            "verdict_blocking": verdict_derived,
            "open_blocking_after_fold": len(open_blocking),
            "contested": contested,
            "new_finding_ids": new_keys,
            "rounds_since_new_finding": qa["rounds_since_new_finding"],
            "verdict_sha256": entry.verdict_sha256,
            "artifact_manifest_hash": manifest_hash,
            "quarantine_released": reconsumed,
        })

        if contested:
            return self._fire_deadlock(
                led, round_n,
                trigger=(f"QA re-raised rejected finding(s) — contested: "
                         f"{', '.join(contested)} (F#5: the deliverer "
                         f"rejected, QA disagrees)"))
        if not open_blocking:
            st.state = STATE_SHIP_SIGNOFF_PENDING
            eng._save_state()
            return None
        cap = self.round_cap()
        if st.qa_round >= cap:
            return self._fire_cap_exceeded(led, round_n, cap, open_blocking)
        if int(qa.get("rounds_since_new_finding", 0)) >= QA_DRY_STOP_THRESHOLD:
            return self._fire_deadlock(
                led, round_n,
                trigger=(f"dry-stop: {qa['rounds_since_new_finding']} "
                         f"consecutive QA round(s) with no NEW finding while "
                         f"open blocking findings persist "
                         f"({', '.join(open_blocking)})"))
        st.state = STATE_TRIAGE_FIX_PENDING
        eng._save_state()
        return None

    def _qa_prompt(self, led: RoundLedger, round_n: int,
                   report_dir: str) -> str:
        eng = self.engine
        st = eng.state
        qa_cfg = self._qa_cfg()
        manifest = led.scope_manifest or {}
        return prompts.project_qa_prompt(
            flow_id=eng.flow_id,
            mission=(eng.charter.get("mission") or {}),
            plan_doc=dict(st.plan_doc or {}),
            round_number=round_n,
            write_allowlist=allowlist.effective_write_allowlist(eng),
            do_not_touch=[str(g) for g in (qa_cfg.get("do_not_touch") or [])],
            report_dir=report_dir,
            stack_recipe=str(qa_cfg.get("stack_recipe") or ""),
            deliberately_not_delivered=list(
                manifest.get("deliberately_not_delivered") or []),
            env_fixtures=list(led.env_fixtures),
            reverify_round_context=(render_reverify_context(led, round_n)
                                    if round_n > 1 else ""))

    def _is_forward_commit_of_baseline(self) -> bool:
        """True iff HEAD moved STRICTLY FORWARD from the round baseline on
        the SAME symbolic ref (QA committed) — the guard's
        unexpected_commits territory. Reset/amend/detach/branch-switch all
        return False (they stay hard fails)."""
        eng = self.engine
        base = eng.state.qa_round_baseline
        if base is None:
            return False
        try:
            current = workspace_fingerprint(eng.repo_dir)
        except FlowHardFail:
            return False  # detached — never forward
        if current.symbolic_ref != base.symbolic_ref:
            return False
        if current.head_oid == base.head_oid:
            return False
        rc, _out, _err = self._deliver._git(
            ["merge-base", "--is-ancestor", base.head_oid, "HEAD"],
            check=False)
        return rc == 0

    def _quarantine_stamp_diff(self, quar: dict) -> Optional[list[str]]:
        """None iff the workspace STILL matches the quarantine-time epoch
        stamp exactly; else the differing fingerprint components (a missing
        stamp counts as fully stale — fail-closed)."""
        stamp = quar.get("workspace")
        if not stamp:
            return list(WorkspaceFingerprint.__dataclass_fields__)
        current = workspace_fingerprint(self.engine.repo_dir,
                                        allow_detached=True)
        return (WorkspaceFingerprint.from_dict(stamp).diff(current)
                or None)

    def _load_quarantined(self, quar: dict) -> dict:
        eng = self.engine
        path = os.path.join(eng.run_dir, str(quar.get("path")))
        if not os.path.isfile(path):
            raise eng._gate_hard_fail(
                f"quarantined QA verdict missing at {quar.get('path')!r} "
                f"(fail-closed)", eng.state.state)
        with open(path, "rb") as fh:
            data = fh.read()
        if _sha256_bytes(data) != quar.get("sha256"):
            raise eng._gate_hard_fail(
                "quarantined QA verdict content no longer matches its "
                "recorded sha256 (tamper; fail-closed)", eng.state.state)
        verdict = json.loads(data.decode("utf-8"))
        err = validate_against(verdict, eng.schemas["qa"])
        if err is not None:
            raise eng._gate_hard_fail(
                f"quarantined QA verdict fails schema validation: {err}",
                eng.state.state)
        return verdict

    def _write_evidence_manifest(self, round_n: int, verdict: dict) -> str:
        """sha256 every file in the round report dir + every verdict-declared
        artifact (a declared artifact that does not exist is a gate failure —
        evidence must be real); manifest.json carries the
        e2e_stage.artifact_manifest_hash. Returns the manifest hash."""
        eng = self.engine
        report_dir = allowlist.qa_report_dir(eng, round_n)
        entries: dict[str, str] = {}
        if os.path.isdir(report_dir):
            for root, _dirs, files in os.walk(report_dir):
                for fn in sorted(files):
                    full = os.path.join(root, fn)
                    rel = os.path.relpath(full, report_dir).replace(
                        os.sep, "/")
                    if rel == "manifest.json":
                        continue
                    entries[rel] = e2e_stage.sha256_file(full)
        report_dir_norm = os.path.normpath(os.path.abspath(report_dir))
        repo_norm = os.path.normpath(os.path.abspath(eng.repo_dir))
        for raw in verdict.get("artifacts") or []:
            rel = str(raw)
            if os.path.isabs(rel):
                # E2E P0-4: real QA sessions echo the ENGINE-INJECTED
                # absolute report dir back in artifacts[] — relativizing a
                # path the engine itself handed out is safe and lossless
                # (report-dir prefix first, repo prefix second). Any OTHER
                # absolute path stays a fail-closed refusal.
                norm = os.path.normpath(rel)
                if norm == report_dir_norm:
                    continue  # the report dir itself — the walk covered it
                if norm.startswith(report_dir_norm + os.sep):
                    rel = os.path.relpath(norm, report_dir_norm).replace(
                        os.sep, "/")
                elif norm.startswith(repo_norm + os.sep):
                    rel = os.path.relpath(norm, repo_norm).replace(
                        os.sep, "/")
                else:
                    raise eng._gate_hard_fail(
                        f"qa verdict artifact {rel!r} is an absolute path "
                        f"outside the report dir and the repo — artifacts "
                        f"must be report-dir- or repo-relative "
                        f"(fail-closed)", eng.state.state)
            if rel in entries:
                continue
            for cand in (os.path.join(report_dir, rel),
                         os.path.join(eng.repo_dir, rel)):
                if os.path.isfile(cand):
                    entries[rel] = e2e_stage.sha256_file(cand)
                    break
            else:
                raise eng._gate_hard_fail(
                    f"qa verdict artifact {rel!r} does not exist — evidence "
                    f"must be real (fail-closed)", eng.state.state)
        artifacts = [{"name": name, "sha256": sha}
                     for name, sha in sorted(entries.items())]
        manifest_hash = e2e_stage.artifact_manifest_hash(artifacts)
        rel_path, manifest_sha = self._write_round_json(round_n, "manifest.json", {
            "schema": "flow-qa-evidence-manifest@1",
            "round": round_n,
            "files": artifacts,
            "artifact_manifest_hash": manifest_hash,
        })
        eng._audit("qa_evidence_manifest", {
            "round": round_n,
            "files": len(artifacts),
            "artifact_manifest_hash": manifest_hash,
            "manifest_path": rel_path,
            "manifest_sha256": manifest_sha,
        })
        return manifest_hash

    # ------------------------------------------------------------------ #
    # Checkpoint firers (qa_pending outcomes).
    # ------------------------------------------------------------------ #
    def _fire_allowlist_violation(self, round_n: int, verdict: dict,
                                  res: Any) -> int:
        eng = self.engine
        st = eng.state
        qa = self.qa_state()
        rel, sha = self._write_round_json(round_n, "verdict.quarantined.json",
                                          verdict)
        # The workspace-EPOCH stamp (D-P1-2): the verdict is reconsumable
        # only while the workspace still matches the state it was produced
        # against; any later move (a revert, even one applied across a
        # crash) makes it stale evidence and forces a fresh QA spawn.
        stamp = workspace_fingerprint(eng.repo_dir, allow_detached=True)
        qa["quarantined_verdict"] = {"path": rel, "sha256": sha,
                                     "round": round_n,
                                     "workspace": stamp.to_dict()}
        base = st.qa_round_baseline
        target_md = json.dumps(base.to_dict(), indent=2, sort_keys=True)
        path, _digest = eng._fire_checkpoint(
            CHECKPOINT_QA_ALLOWLIST_VIOLATION,
            context_md=(
                f"The QA round-{round_n} write gate found writes OUTSIDE the "
                f"allowlist (round baseline `{base.head_oid[:12]}` on "
                f"`{base.symbolic_ref}`). The round's verdict is QUARANTINED "
                f"(`{rel}`) — NOT triaged — until this pause is resolved. The "
                f"engine never reverts silently.\n\n"
                + allowlist.render_guard_violation_md(res)
                + "\n\nRevert target (the round baseline fingerprint — the "
                  "natural `revert_and_resume` target):\n"
                  "```json\n" + target_md + "\n```"),
            options_md=("- revert_and_resume (target fingerprint; discards "
                        "the violating writes AND the quarantined verdict — "
                        "the QA round re-runs)\n"
                        "- extend_allowlist (allowlist_delta = the COMPLETE "
                        "post-change allowlist + rationale; appends a SIGNED "
                        "signoff delta, then the guard re-runs — clean ⇒ the "
                        "quarantined verdict is released, no re-spawn)\n"
                        "- abort (rationale)"),
            resume_state=STATE_QA_PENDING,
            reason=(f"qa_allowlist_violation round {round_n}: "
                    f"{res.detail() or 'writes outside the allowlist'}"))
        eng._audit("qa_allowlist_violation", {
            "round": round_n,
            "out_of_scope": sorted(set(res.out_of_scope)),
            "protected_hits": [{"path": p, "surface": sid}
                               for p, sid in res.protected_hits],
            "symlink_or_gitlink": [{"kind": k, "path": p}
                                   for k, p in res.symlink_or_gitlink],
            "unexpected_commits": res.unexpected_commits,
            "quarantined_verdict": dict(qa["quarantined_verdict"]),
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    def _fire_deadlock(self, led: RoundLedger, round_n: int, *,
                       trigger: str) -> int:
        eng = self.engine
        contested = sorted(
            f.id for f in led.current_findings(PHASE_QA).values()
            if f.status == STATUS_CONTESTED)
        open_blocking = led.open_blocking_ids(PHASE_QA)
        arbitrate_set = sorted(set(contested) | set(open_blocking))
        path, _digest = eng._fire_checkpoint(
            CHECKPOINT_QA_TRIAGE_DEADLOCK,
            context_md=(
                f"The QA↔triage loop deadlocked after QA round {round_n}.\n\n"
                f"**Trigger**: {trigger}\n\n"
                f"Findings to arbitrate (EVERY id below needs a resolution — "
                f"`fix_required` re-opens it for a triage round, "
                f"`rejection_upheld` closes it as resolved):\n"
                + "\n".join(f"- {fid}" for fid in arbitrate_set) + "\n\n"
                + led.render_for_prompt(PHASE_QA)),
            options_md=("- arbitrate (per finding id: fix_required | "
                        "rejection_upheld, each with rationale)\n"
                        "- abort (rationale)"),
            resume_state=STATE_TRIAGE_FIX_PENDING,
            reason=f"qa_triage_deadlock: {trigger}")
        eng._audit("qa_triage_deadlock", {
            "round": round_n, "trigger": trigger,
            "contested": contested, "open_blocking": open_blocking,
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    def _fire_cap_exceeded(self, led: RoundLedger, round_n: int, cap: int,
                           open_blocking: list[str]) -> int:
        eng = self.engine
        path, _digest = eng._fire_checkpoint(
            CHECKPOINT_QA_ROUND_CAP_EXCEEDED,
            context_md=(
                f"QA round {round_n} ended with open blocking finding(s) at "
                f"the round cap (qa_round {round_n} ≥ cap {cap} — EXPLICIT "
                f"boundary: a clean round {round_n} would have shipped).\n\n"
                f"Open blocking: {', '.join(open_blocking)}\n\n"
                + led.render_for_prompt(PHASE_QA)),
            options_md=("- grant_rounds (additional_rounds 1..3 + WRITTEN "
                        "rationale — the over-cap discipline; the flow "
                        "re-enters triage for the open findings)\n"
                        "- abort (rationale)"),
            resume_state=STATE_TRIAGE_FIX_PENDING,
            reason=(f"qa_round_cap_exceeded: round {round_n} ≥ cap {cap} "
                    f"with {len(open_blocking)} open blocking finding(s)"))
        eng._audit("qa_round_cap_exceeded", {
            "round": round_n, "cap": cap, "open_blocking": open_blocking,
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    # ------------------------------------------------------------------ #
    # triage_fix_pending — the handler.
    # ------------------------------------------------------------------ #
    def step_triage(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        eng._assert_signoff_fresh()
        qa = self.qa_state()
        round_n = st.qa_round
        if round_n < 1:
            raise FlowHardFail("triage_fix_pending before any QA round",
                               state=st.state)
        led = self.load_ledger()
        last = qa.get("last_qa_verdict")
        if not last or int(last.get("round", -1)) != round_n:
            raise eng._gate_hard_fail(
                f"no consumed QA verdict on record for round {round_n} — "
                f"cannot triage (fail-closed)", st.state)
        vpath = os.path.join(eng.run_dir, str(last.get("path")))
        if not os.path.isfile(vpath):
            raise eng._gate_hard_fail(
                f"recorded QA verdict missing at {last.get('path')!r} "
                f"(fail-closed)", st.state)
        with open(vpath, "rb") as fh:
            vbytes = fh.read()
        if _sha256_bytes(vbytes) != last.get("sha256"):
            raise eng._gate_hard_fail(
                "recorded QA verdict no longer matches its sha256 (tamper; "
                "fail-closed)", st.state)

        dnt_patterns, dnt_compiled, protected = self._scope_envelope(led)
        eval_cmd = str((((eng.charter.get("tooling") or {}).get("eval"))
                        or {}).get("cmd") or "")
        if not eval_cmd:
            raise eng._gate_hard_fail(
                "flow charter carries no tooling.eval.cmd — the triage eval "
                "gate cannot run (fail-closed)", st.state)

        manifest = led.scope_manifest or {}
        grant = [str(s)
                 for s in ((st.skill_grant or {}).get("accepted") or [])]
        retry_tail = ""
        while True:
            open_blocking_before = set(led.open_blocking_ids(PHASE_QA))
            prompt = prompts.project_triage_prompt(
                flow_id=eng.flow_id,
                mission=(eng.charter.get("mission") or {}),
                plan_doc=dict(st.plan_doc or {}),
                qa_round=round_n,
                qa_verdict_json=vbytes.decode("utf-8", "replace"),
                round_history_md=led.render_for_prompt(PHASE_QA),
                open_blocking_ids=sorted(open_blocking_before),
                locked_decisions=list(
                    manifest.get("locked_decisions") or []),
                do_not_touch=dnt_patterns,
                deliberately_not_delivered=list(
                    manifest.get("deliberately_not_delivered") or []),
                eval_cmd=eval_cmd,
                granted_skills=grant,
                eval_retry_context=retry_tail)
            tverdict = eng._spawn(ROLE_TRIAGE, prompt, "triage")

            if int(tverdict.get("round", -1)) != round_n:
                raise eng._gate_hard_fail(
                    f"triage verdict reports round {tverdict.get('round')!r} "
                    f"but the engine is triaging QA round {round_n} "
                    f"(self-report mismatch)", st.state)
            accepted_ids, rejected_ids = self._apply_dispositions(
                led, tverdict, open_blocking_before)
            self.save_ledger(led)

            rc = self._triage_scope_gates(dnt_compiled, protected)
            if rc is not None:
                return rc  # scope_deviation pause

            eng._assert_signoff_fresh()
            label = f"triage-s{st.spawn_count:04d}"
            ok, tail = self._deliver._run_eval_gate(label=label, cmd=eval_cmd)
            if ok:
                break
            if int(qa.get("triage_eval_retry_round", 0)) != round_n:
                # ROUND-SCOPED single retry, persisted BEFORE the re-spawn: a
                # crash in between must never mint a second in-envelope
                # retry, and a LATER round's gate gets its own fresh retry
                # (the deliver-entry eval_retry_used flag stays deliver's).
                qa["triage_eval_retry_round"] = round_n
                eng._audit("eval_retry_armed", {
                    "label": label, "phase": "triage", "round": round_n,
                    "tail_sha256": hashlib.sha256(
                        tail.encode("utf-8")).hexdigest()})
                eng._save_state()
                # A silent eval failure (exit != 0, no output) still gets a
                # non-empty retry context — the retry spawn must always know
                # it IS the single bounded retry.
                retry_tail = tail or (f"(eval command exited non-zero with "
                                      f"no output: {eval_cmd})")
                continue
            raise eng._gate_hard_fail(
                f"triage eval gate (charter tooling.eval.cmd) failed after "
                f"the single permitted triage re-spawn (QA round {round_n}); "
                f"latest failure tail:\n{tail}", st.state)

        # Clean-tree gate + next-round baseline in ONE shared notion
        # (allowlist.capture_round_baseline): triage must have COMMITTED its
        # work — only QA's allowlisted, legitimately-uncommitted evidence
        # artifacts are exempt (they passed the write gate; QA never commits;
        # an all-rejected triage changes nothing).
        try:
            fp = allowlist.capture_round_baseline(eng)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"triage round {round_n} did not leave a committable "
                f"workspace: {exc.reason}", st.state)
        qa.pop("triage_eval_retry_round", None)
        st.state = STATE_QA_PENDING
        eng._audit("triage_round", {
            "round": round_n,
            "accepted": sorted(accepted_ids),
            "rejected": sorted(rejected_ids),
            "commit_ref": tverdict.get("commit_ref"),
            "next_round_baseline_head": fp.head_oid,
        })
        eng._save_state()
        return None

    def _apply_dispositions(self, led: RoundLedger, tverdict: dict,
                            open_blocking_before: set) -> tuple[set, set]:
        """Validate EVERYTHING first (fail-closed, nothing half-applied), then
        mutate the ledger snapshot. Returns (accepted_ids, rejected_ids)."""
        eng = self.engine
        st = eng.state
        current = led.current_findings(PHASE_QA)
        dispositions = list(tverdict.get("dispositions") or [])
        seen: set = set()
        accepted: set = set()
        rejected: set = set()
        for d in dispositions:
            fid = str(d.get("finding_id"))
            disp = str(d.get("disposition"))
            if fid in seen:
                raise eng._gate_hard_fail(
                    f"triage carries DUPLICATE dispositions for finding "
                    f"{fid!r} (fail-closed)", st.state)
            seen.add(fid)
            rec = current.get(fid)
            if rec is None:
                raise eng._gate_hard_fail(
                    f"triage disposition names UNKNOWN finding id {fid!r} "
                    f"(fail-closed)", st.state)
            if rec.status in (STATUS_CONTESTED, STATUS_RESOLVED):
                raise eng._gate_hard_fail(
                    f"triage disposition for finding {fid!r} would overwrite "
                    f"its HUMAN-OWNED status {rec.status!r} (fail-closed)",
                    st.state)
            (accepted if disp == "accepted" else rejected).add(fid)
        missing = sorted(open_blocking_before - seen)
        if missing:
            raise eng._gate_hard_fail(
                f"triage is missing a disposition for open blocking "
                f"finding(s): {', '.join(missing)} — EVERY open blocking id "
                f"must be dispositioned (fail-closed)", st.state)
        commit_ref = tverdict.get("commit_ref")
        if accepted:
            if not commit_ref:
                raise eng._gate_hard_fail(
                    f"triage accepted {len(accepted)} finding(s) but carries "
                    f"no fix commit_ref (fail-closed)", st.state)
            self._verify_fix_commit(str(commit_ref))
        else:
            if commit_ref:
                raise eng._gate_hard_fail(
                    f"triage rejected EVERY finding yet cites a commit_ref "
                    f"({commit_ref!r}) — an all-rejected triage changes "
                    f"nothing (fail-closed)", st.state)
            try:
                allowlist.assert_head_equals_baseline(
                    eng, when="all-rejected triage (must change nothing)")
            except FlowHardFail as exc:
                raise eng._gate_hard_fail(exc.reason, st.state)
        for d in dispositions:
            fid = str(d.get("finding_id"))
            if str(d.get("disposition")) == "accepted":
                led.set_status(PHASE_QA, fid, STATUS_FIXED,
                               rationale=str(d.get("rationale") or ""),
                               commit_ref=str(commit_ref))
            else:
                led.set_status(PHASE_QA, fid, STATUS_REJECTED,
                               rationale=str(d.get("rationale") or ""))
        return accepted, rejected

    def _verify_fix_commit(self, commit_ref: str) -> None:
        """The cited fix commit must exist, be reachable from HEAD, and be
        NEW since the round baseline (a pre-round commit is not a fix)."""
        eng = self.engine
        st = eng.state
        git = self._deliver._git
        rc, out, _err = git(["rev-parse", "--verify", "--quiet",
                             f"{commit_ref}^{{commit}}"], check=False)
        if rc != 0 or not out.strip():
            raise eng._gate_hard_fail(
                f"triage commit_ref {commit_ref!r} does not resolve to a "
                f"commit in this repo (fail-closed)", st.state)
        oid = out.strip()
        rc, _out, _err = git(["merge-base", "--is-ancestor", oid, "HEAD"],
                             check=False)
        if rc != 0:
            raise eng._gate_hard_fail(
                f"triage commit_ref {commit_ref!r} is not reachable from "
                f"HEAD (fail-closed)", st.state)
        base = st.qa_round_baseline
        rc, _out, _err = git(["merge-base", "--is-ancestor", oid,
                              base.head_oid], check=False)
        if rc == 0:
            raise eng._gate_hard_fail(
                f"triage commit_ref {commit_ref!r} predates the QA round "
                f"baseline — it cannot be this round's fix (fail-closed)",
                st.state)

    def _triage_scope_gates(self, dnt_compiled: list,
                            protected: Any) -> Optional[int]:
        """R2 P0-3: the scope 闸 runs on EVERY triage change — the
        per-operation delta (round baseline..HEAD) AND the cumulative delta
        vs the signed plan (pre_deliver_baseline..HEAD)."""
        eng = self.engine
        st = eng.state
        gates = (
            ("per-operation", st.qa_round_baseline),
            ("cumulative", st.pre_deliver_baseline),
        )
        for label, base in gates:
            if base is None:
                raise eng._gate_hard_fail(
                    f"triage {label} scope gate reached without its baseline "
                    f"(chassis invariant broken; fail-closed)", st.state)
            try:
                res = scope_guard.check_scope(
                    eng.repo_dir, base.head_oid,
                    do_not_touch=dnt_compiled, protected=protected)
            except FlowHardFail as exc:
                raise eng._gate_hard_fail(
                    f"triage {label} scope guard could not run: "
                    f"{exc.reason}", st.state)
            if res.ok:
                eng._audit("scope_guard_pass", {
                    "phase": f"triage-{label}",
                    "baseline": base.head_oid,
                    "head": res.head_oid,
                    "touched": len(res.touched)})
                continue
            # Classified fire (G2 P1-1, shared with the deliver gates):
            # protected-baseline hits ⇒ forbidden_list_redline (revert/abort
            # only); charter-scope hits ⇒ scope_deviation.
            return self._deliver.fire_scope_checkpoint(
                res,
                intro=(
                    f"The mechanical scope guard found the TRIAGE change set "
                    f"({label} delta vs `{base.head_oid[:12]}`) touching the "
                    f"signed plan's do_not_touch globs and/or protected "
                    f"surfaces (R2 P0-3: every triage change is gated)."),
                resume_state=STATE_TRIAGE_FIX_PENDING,
                phase=label)
        return None

    # ------------------------------------------------------------------ #
    # ship_signoff_pending — the handler.
    # ------------------------------------------------------------------ #
    def step_ship_signoff(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        eng._assert_signoff_fresh()
        led = self.load_ledger()
        contested = sorted(
            f.id for f in led.current_findings(PHASE_QA).values()
            if f.status == STATUS_CONTESTED)
        open_blocking = led.open_blocking_ids(PHASE_QA)
        if contested or open_blocking:
            raise eng._gate_hard_fail(
                f"ship gate reached with open blocking/contested findings "
                f"({', '.join(open_blocking + contested)}) — chassis "
                f"invariant broken (fail-closed)", st.state)

        try:
            doc = signoff.load_signoff(eng)
            chain_problem = signoff.verify_chain(doc)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"ship summary needs the signoff document: {exc.reason}",
                st.state)
        if chain_problem is not None:
            raise eng._gate_hard_fail(
                f"signoff delta chain unusable at the ship gate: "
                f"{chain_problem}", st.state)
        eff_digest = signoff.effective_digest(doc)
        try:
            fp = workspace_fingerprint(eng.repo_dir)  # strict
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"final head not bindable at the ship gate: {exc.reason}",
                st.state)

        # Cumulative diff summary — collected BEFORE RESULTS.md exists so the
        # summary (and hence results_sha) is stable across re-entries.
        base = st.pre_deliver_baseline
        if base is None:
            raise eng._gate_hard_fail(
                "ship gate reached without a pre-deliver baseline "
                "(chassis invariant broken; fail-closed)", st.state)
        try:
            committed, _sp = scope_guard.collect_committed(
                eng.repo_dir, base.head_oid)
            worktree, _wsp = scope_guard.collect_worktree(eng.repo_dir)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"ship diff summary could not be collected: {exc.reason}",
                st.state)
        rp = results_path(eng)
        results_rel = os.path.relpath(rp, eng.repo_dir).replace(os.sep, "/")
        worktree = sorted({p for p in worktree if p != results_rel})

        results_md = prompts.project_ship_summary(
            flow_id=eng.flow_id,
            mission=(eng.charter.get("mission") or {}),
            plan_doc=dict(st.plan_doc or {}),
            effective_signoff_digest=eff_digest,
            final_head={"oid": fp.head_oid, "ref": fp.symbolic_ref},
            qa_round_rows=self._round_rows(led),
            eval_rows=self._eval_rows(),
            environmental=[e for e in led.env_fixtures
                           if str(e.get("id", "")).startswith(
                               ENV_FIXTURE_PREFIX)],
            committed_paths=sorted(set(committed)),
            worktree_paths=worktree)
        os.makedirs(os.path.dirname(rp), exist_ok=True)
        data = results_md.encode("utf-8")
        with open(rp, "wb") as fh:
            fh.write(data)
        results_sha = _sha256_bytes(data)
        ledger_digest = led.digest()
        plan_sha = str((st.plan_doc or {}).get("sha256") or "")

        path, _digest = eng._fire_checkpoint(
            CHECKPOINT_FLOW_SHIP_SIGNOFF,
            context_md=(
                f"QA closed with 0 open blocking findings — the flow is "
                f"blocked on the HUMAN ship signoff (v1 has NO auto-ship).\n\n"
                f"Ship summary: `{results_rel}` (sha256 `{results_sha}`)\n\n"
                f"The ship decision MUST bind exactly these five values "
                f"(any later signoff delta moves the chain head and "
                f"invalidates an already-authored ship decision):\n"
                f"- effective_signoff_digest: `{eff_digest}`\n"
                f"- final_head: `{fp.head_oid}` on `{fp.symbolic_ref}`\n"
                f"- plan_sha: `{plan_sha}`\n"
                f"- ledger_digest: `{ledger_digest}`\n"
                f"- results_sha: `{results_sha}`\n\n"
                f"Sign via the flow CLI `--sign-ship --flow-id "
                f"{eng.flow_id}` (computes + ingests the ship decision), or "
                f"author a `no_ship` decision with a rationale."),
            options_md=(f"- ship: flow CLI `--sign-ship --flow-id "
                        f"{eng.flow_id}`\n"
                        f"- no_ship (decision file, rationale required)"),
            resume_state=STATE_SHIP_SIGNOFF_PENDING,
            reason="flow ship signoff pending (human gate)")
        eng._audit("flow_ship_signoff_gate", {
            "effective_signoff_digest": eff_digest,
            "final_head": {"oid": fp.head_oid, "ref": fp.symbolic_ref},
            "plan_sha": plan_sha,
            "ledger_digest": ledger_digest,
            "results_sha": results_sha,
            "results_path": results_rel,
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    def _round_rows(self, led: RoundLedger) -> list[dict]:
        """轮次算术 rows: per round — findings raised (P0+P1), dispositions
        THIS round (status changes vs the previous snapshot), open blocking
        remaining after the round's final (post-triage) snapshot."""
        rows: list[dict] = []
        prev_status: dict[str, str] = {}
        for r in led.rounds_for(PHASE_QA):
            fixed = rejected = resolved = 0
            for f in r.findings:
                before = prev_status.get(f.id)
                if f.status != before:
                    if f.status == STATUS_FIXED:
                        fixed += 1
                    elif f.status == STATUS_REJECTED:
                        rejected += 1
                    elif f.status == STATUS_RESOLVED:
                        resolved += 1
            remaining = sum(1 for f in r.findings if f.blocking)
            rows.append({
                "round": r.round,
                "phase": r.phase,
                "reported": r.reported_blocking_count,
                "fixed": fixed,
                "rejected": rejected,
                "resolved": resolved,
                "remaining": remaining,
            })
            prev_status = {f.id: f.status for f in r.findings}
        return rows

    def _eval_rows(self) -> list[dict]:
        rows: list[dict] = []
        if not os.path.isfile(self.engine._ledger_path):
            return rows
        for e in audit.read_events(self.engine._ledger_path):
            if e.get("type") != "flow_eval_run":
                continue
            p = e.get("payload") or {}
            rows.append({
                "label": p.get("label"),
                "cmd": p.get("cmd"),
                "returncode": p.get("returncode"),
                "timed_out": p.get("timed_out"),
                "ok": p.get("ok"),
                "evidence_dir": p.get("evidence_dir"),
            })
        return rows

    # ------------------------------------------------------------------ #
    # Decision validators (PRE-JOURNAL, fail-closed refusals).
    # ------------------------------------------------------------------ #
    def validate_ship(self, decision: dict) -> None:
        """The ship variant MUST bind the LIVE five values (R3 P0-3): the
        signoff DELTA-CHAIN HEAD + final_head{oid,ref} + plan_sha +
        ledger_digest + results_sha. Any mismatch — including a signoff delta
        appended after the decision was authored — is a refusal."""
        eng = self.engine
        status, reasons = signoff.plan_signoff_status(eng)
        if status != signoff.STATUS_SIGNED:
            raise FlowHardFail(
                f"ship decision refused — plan signoff is {status}: "
                + "; ".join(reasons))
        # D-P2-2 on the CONSUME path too: a provided ship decision file
        # bypasses sign_ship, and dirt can also appear between authoring
        # and ingestion — the single consume authority re-checks.
        assert_ship_worktree_clean(eng)
        live, problems = live_ship_bindings(eng)
        if problems:
            raise FlowHardFail(
                "ship decision refused — live bindings not computable: "
                + "; ".join(problems))
        action = decision.get("action") or {}
        mismatches: list[str] = []
        for key in _SHIP_BINDING_KEYS:
            if action.get(key) != live.get(key):
                if key == "effective_signoff_digest":
                    mismatches.append(
                        "effective_signoff_digest (the signoff delta chain "
                        "moved after this decision was authored — a stale "
                        "ship decision is never replayed)")
                else:
                    mismatches.append(key)
        if mismatches:
            raise FlowHardFail(
                "ship decision refused — binding mismatch: "
                + "; ".join(mismatches))

    def validate_arbitrate(self, decision: dict) -> None:
        led = self.load_ledger()
        contested = {f.id for f in led.current_findings(PHASE_QA).values()
                     if f.status == STATUS_CONTESTED}
        open_blocking = set(led.open_blocking_ids(PHASE_QA))
        presented = contested | open_blocking
        resolutions = list(
            (decision.get("action") or {}).get("resolutions") or [])
        ids: list[str] = [str(r.get("finding_id")) for r in resolutions]
        if len(ids) != len(set(ids)):
            raise FlowHardFail(
                "arbitrate decision refused — duplicate finding resolutions")
        unknown = sorted(set(ids) - presented)
        if unknown:
            raise FlowHardFail(
                f"arbitrate decision refused — resolution(s) for finding(s) "
                f"not up for arbitration: {', '.join(unknown)}")
        missing = sorted(presented - set(ids))
        if missing:
            raise FlowHardFail(
                f"arbitrate decision refused — missing resolution(s) for: "
                f"{', '.join(missing)} (every contested/open blocking id "
                f"must be arbitrated)")

    def validate_extend_allowlist(self, decision: dict) -> None:
        eng = self.engine
        delta = [str(g) for g in
                 ((decision.get("action") or {}).get("allowlist_delta") or [])]
        try:
            current = allowlist.effective_write_allowlist(eng)
        except FlowHardFail as exc:
            raise FlowHardFail(
                f"extend_allowlist refused — current allowlist unusable: "
                f"{exc.reason}")
        norm = {str(g).strip().rstrip("/") for g in delta}
        missing = sorted({str(g).strip().rstrip("/") for g in current} - norm)
        if missing:
            raise FlowHardFail(
                f"extend_allowlist refused — allowlist_delta must be the "
                f"COMPLETE effective allowlist (missing current entries: "
                f"{', '.join(missing)})")
        allowlist.compile_allowlist(delta)  # safe subset + no whole-repo glob

    def validate_revert_and_resume(self, decision: dict) -> None:
        tf = (decision.get("action") or {}).get("target_fingerprint") or {}
        if str(tf.get("symbolic_ref")) == DETACHED:
            raise FlowHardFail(
                "revert_and_resume refused — the target fingerprint records "
                "a DETACHED head; a detached target is never restorable "
                "(R3 P0-2)")
        rc, out, _err = self._deliver._git(
            ["rev-parse", "--verify", "--quiet",
             f"{tf.get('head_oid')}^{{commit}}"], check=False)
        if rc != 0 or not out.strip():
            raise FlowHardFail(
                f"revert_and_resume refused — target head_oid "
                f"{str(tf.get('head_oid'))[:12]}… is not a commit in this "
                f"repo")

    # ------------------------------------------------------------------ #
    # Decision appliers (mutate state ONLY — the journal machinery persists).
    # ------------------------------------------------------------------ #
    def apply_grant_rounds(self, entry: Any) -> None:
        action = entry.decision.get("action") or {}
        extra = int(action.get("additional_rounds", 0))
        if extra < 1:
            raise FlowHardFail("grant_rounds decision without a positive "
                               "additional_rounds grant (fail-closed)")
        qa = self.qa_state()
        qa["granted_rounds"] = int(qa.get("granted_rounds", 0)) + extra
        qa.setdefault("grants", []).append({
            "additional_rounds": extra,
            "rationale": str(action.get("rationale") or "")})
        self.engine._resume_from_pause(entry)  # → triage_fix_pending

    def apply_arbitrate(self, entry: Any) -> None:
        eng = self.engine
        st = eng.state
        led = self.load_ledger()
        any_reopened = False
        for r in (entry.decision.get("action") or {}).get("resolutions") or []:
            fid = str(r.get("finding_id"))
            rationale = str(r.get("rationale") or "")
            if str(r.get("resolution")) == "fix_required":
                led.set_status(PHASE_QA, fid, STATUS_OPEN,
                               rationale=rationale)
                any_reopened = True
            else:
                led.set_status(PHASE_QA, fid, STATUS_RESOLVED,
                               rationale=rationale)
        self.save_ledger(led)
        # Human re-arm: the dry-stop accumulator restarts under the
        # arbitrated state (mirror of the plan loop's rearm semantics).
        self.qa_state()["rounds_since_new_finding"] = 0
        st.halt = None
        if any_reopened:
            st.state = STATE_TRIAGE_FIX_PENDING
            return
        remaining = led.derived_blocking_count(PHASE_QA)
        if remaining:
            raise FlowHardFail(
                f"arbitration left {remaining} open blocking finding(s) with "
                f"no re-opened fix path — refusing an inconsistent resume "
                f"(fail-closed)")
        st.state = STATE_SHIP_SIGNOFF_PENDING

    def apply_extend_allowlist(self, entry: Any) -> None:
        # The signoff delta itself ran as this entry's journaled external
        # effect (exec_extend_allowlist); the quarantined verdict stays — the
        # re-entered qa_pending re-runs the guard under the extended
        # authority and a clean run releases it (no re-spawn).
        self.engine._resume_from_pause(entry)  # → qa_pending

    def apply_ship(self, entry: Any) -> None:
        eng = self.engine
        st = eng.state
        action = dict(entry.decision.get("action") or {})
        st.halt = None
        st.state = STATE_DONE
        eng._audit("flow_shipped", {
            "signer": entry.decision.get("signer"),
            "bindings": {k: action.get(k) for k in _SHIP_BINDING_KEYS},
        })

    def apply_no_ship(self, entry: Any) -> None:
        st = self.engine.state
        rationale = str((entry.decision.get("action") or {})
                        .get("rationale", ""))
        st.halt = {
            "checkpoint_id": entry.checkpoint_id,
            "checkpoint_digest": entry.checkpoint_digest,
            "reason": f"no_ship human decision: {rationale}",
            # empty ⇒ terminal (EXIT_ENDED rc11), never re-entered.
            "halt_resume_state": "",
        }
        st.state = STATE_HALTED

    def apply_revert_and_resume(self, entry: Any) -> None:
        """Quarantine-aware wrapper over the chassis applier: ANY applied
        revert DISCARDS a live quarantined verdict — keyed on the ACTION
        KIND, not the checkpoint id (D-P1-2: after a crash between the
        revert effect and the applied persist, the human's revert decision
        lands on the inflight_recovery pause, and a checkpoint-id key would
        skip the discard, laundering the tainted verdict back in through
        reconsume). The workspace-epoch stamp on the quarantine is the
        second, independent guard on the reconsume path itself. The QA
        round re-runs against the restored baseline with a FRESH spawn."""
        qa = self.qa_state()
        quar = qa.pop("quarantined_verdict", None)
        if quar is not None:
            self.engine._audit("qa_quarantine_discarded", {
                "recorded_round": quar.get("round"),
                "reason": "revert_and_resume applied — the QA round "
                          "re-runs with a fresh spawn",
                "resolved_checkpoint": entry.checkpoint_id})
        self.engine._apply_revert_and_resume(entry)

    # ------------------------------------------------------------------ #
    # External-effect executors (R3 P0-4).
    # ------------------------------------------------------------------ #
    def exec_revert_and_resume(
            self, payload: dict,
            pre_fp: WorkspaceFingerprint) -> Optional[WorkspaceFingerprint]:
        """The REAL git revert: restore tracked content/index/HEAD to the
        target fingerprint's commit+branch and remove untracked files —
        EXCEPT the ``baseline_exempt_paths`` inventory (D-P1-1a): a round-≥2
        baseline's fingerprint hashes QA's legitimately-uncommitted
        allowlisted artifacts, so a blanket ``git clean`` would both destroy
        QA's evidence and make the declared target unreachable (the
        post-verify could never match). Ignored paths are never touched
        (engine artifacts in ignored dirs survive). Returns the target
        fingerprint; the chassis verifies the post-effect workspace against
        it component-by-component — a genuinely unreproducible target (e.g.
        an inventoried artifact whose content was later modified) escalates
        there as a RESUMABLE inflight_recovery (D-P1-1b), with the evidence
        left intact."""
        eng = self.engine
        tf = WorkspaceFingerprint.from_dict(
            dict(payload.get("target_fingerprint") or {}))
        if tf.symbolic_ref == DETACHED:
            raise FlowHardFail(
                "revert_and_resume executor refused a DETACHED target "
                "(fail-closed)")
        git = self._deliver._git
        rc, out, _err = git(["rev-parse", "--verify", "--quiet",
                             f"{tf.head_oid}^{{commit}}"], check=False)
        if rc != 0 or not out.strip():
            raise FlowHardFail(
                f"revert target {tf.head_oid[:12]}… is not a commit in this "
                f"repo (fail-closed)")
        git(["update-ref", tf.symbolic_ref, tf.head_oid])
        git(["symbolic-ref", "HEAD", tf.symbolic_ref])
        git(["reset", "--hard", "-q", tf.head_oid])
        preserved, removed = self._remove_untracked_except_inventory()
        eng._audit("revert_executed", {
            "target_head": tf.head_oid,
            "target_ref": tf.symbolic_ref,
            "untracked_removed": removed,
            "untracked_preserved": preserved,
        })
        return tf

    def _remove_untracked_except_inventory(self) -> tuple[list[str],
                                                          list[str]]:
        """Delete every untracked (never ignored) path EXCEPT the
        ``baseline_exempt_paths`` inventory keys — the artifacts the current
        round baseline's fingerprint expects to exist. Returns
        (preserved, removed) path lists (audited)."""
        eng = self.engine
        inventory = set(((eng.state.qa_loop or {})
                         .get("baseline_exempt_paths") or {}))
        preserved: list[str] = []
        removed: list[str] = []
        for status, path in worktree_status(eng.repo_dir):
            if status != "??":
                continue  # reset --hard already restored tracked content
            if path in inventory:
                preserved.append(path)
                continue
            full = os.path.join(eng.repo_dir, path)
            try:
                if os.path.islink(full) or os.path.isfile(full):
                    os.unlink(full)
                elif os.path.isdir(full):
                    # an untracked dir git refused to recurse into (a nested
                    # repo / would-be gitlink) — remove it whole.
                    shutil.rmtree(full)
            except OSError as exc:
                raise FlowHardFail(
                    f"revert could not remove untracked path {path!r}: {exc} "
                    f"(fail-closed)")
            removed.append(path)
        return sorted(preserved), sorted(removed)

    def exec_extend_allowlist(
            self, payload: dict,
            pre_fp: WorkspaceFingerprint) -> Optional[WorkspaceFingerprint]:
        """Append the signed allowlist_extension delta (content = the
        COMPLETE post-change allowlist — R2 P0-4; moves the chain head, which
        invalidates any previously authored ship decision). IDEMPOTENT: a
        crash-redo that finds the identical delta already at the chain tail
        skips the append (never a duplicate chain element)."""
        eng = self.engine
        delta = [str(g) for g in (payload.get("allowlist_delta") or [])]
        content = {"write_allowlist": delta}
        doc = signoff.load_signoff(eng)
        deltas = doc.get("deltas") or []
        if deltas and deltas[-1].get("kind") == "allowlist_extension" \
                and dict(deltas[-1].get("content") or {}) == content:
            return None  # already applied (crash-window redo)
        signer = "human"
        for entry in reversed(eng.state.decision_journal):
            if entry.phase == PHASE_VALIDATED and \
                    dict(entry.decision.get("action") or {}) == payload:
                signer = str(entry.decision.get("signer") or "human")
                break
        signoff.append_delta(eng, kind="allowlist_extension",
                             content=content, signer=signer)
        return None  # no workspace change to post-verify


def wire(engine: FlowEngine) -> QALoop:
    """Register the Cluster D surface on a chassis instance: the three
    handlers, the decision appliers/validators, and the REAL effect
    executors. Returns the QALoop bundle."""
    loop = QALoop(engine)
    engine.register_handler(STATE_QA_PENDING, loop.step_qa)
    engine.register_handler(STATE_TRIAGE_FIX_PENDING, loop.step_triage)
    engine.register_handler(STATE_SHIP_SIGNOFF_PENDING,
                            loop.step_ship_signoff)
    engine.register_decision_applier("grant_rounds", loop.apply_grant_rounds)
    engine.register_decision_applier("arbitrate", loop.apply_arbitrate)
    engine.register_decision_applier("extend_allowlist",
                                     loop.apply_extend_allowlist,
                                     external_effect=True)
    engine.register_decision_applier("ship", loop.apply_ship)
    engine.register_decision_applier("no_ship", loop.apply_no_ship)
    engine.register_decision_applier("revert_and_resume",
                                     loop.apply_revert_and_resume)
    engine.register_effect_executor("revert_and_resume",
                                    loop.exec_revert_and_resume)
    engine.register_effect_executor("extend_allowlist",
                                    loop.exec_extend_allowlist)
    engine.register_decision_validator("ship", loop.validate_ship)
    engine.register_decision_validator("arbitrate", loop.validate_arbitrate)
    engine.register_decision_validator("extend_allowlist",
                                       loop.validate_extend_allowlist)
    engine.register_decision_validator("revert_and_resume",
                                       loop.validate_revert_and_resume)
    return loop


__all__ = [
    "CHECKPOINT_QA_ALLOWLIST_VIOLATION",
    "CHECKPOINT_QA_TRIAGE_DEADLOCK",
    "CHECKPOINT_QA_ROUND_CAP_EXCEEDED",
    "CHECKPOINT_FLOW_SHIP_SIGNOFF",
    "QA_DRY_STOP_THRESHOLD",
    "DEFAULT_QA_MAX_ROUNDS",
    "ENV_FIXTURE_PREFIX",
    "RESULTS_FILENAME",
    "results_path",
    "assert_ship_worktree_clean",
    "live_ship_bindings",
    "render_reverify_context",
    "sign_ship",
    "QALoop",
    "wire",
]
