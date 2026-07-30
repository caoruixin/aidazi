#!/usr/bin/env python3
"""flow.plan_loop — the plan ↔ plan-review convergence loop + plan signoff gate
(flow-orchestration PLAN §4.2 plan_pending / plan_review_pending /
plan_signoff_pending; §5.2 plan_review_nonconvergence; flow-loop.md §4.3 #2/#3).

Plugs into the Cluster A chassis EXCLUSIVELY through the registration APIs:
``wire(engine)`` registers the three state handlers, the ``rearm`` /
``re_scope`` decision appliers, the signoff freshness verifier, and the
skill-grant charter-overlay spawn provider.

Termination is loop_controller.decide() — NEVER reimplemented here:
- ADVANCE (clean pass)          → plan_signoff_pending
- CONTINUE                      → plan_pending (round + 1)
- HALT/MAX_ROUNDS               → plan_review_nonconvergence (threshold: the
  armed window's completed reviews ≥ its budget — charter
  ``tooling.plan_review.nonconvergence_review_threshold``, default 8;
  ``max_fix_rounds = budget - 1`` because decide() trips on ``fix_round > max``
  while flow-loop.md triggers at ``completed rounds ≥ threshold``)
- HALT/CONVERGED_DRY (2 rounds no new finding keys while FAIL)
                                → plan_review_nonconvergence (contested)
- plus ONE structural trigger outside decide()'s vocabulary: the same P0
  finding key OPEN in ≥ 3 consecutive review rounds (read off ledger
  snapshots) → plan_review_nonconvergence.

The ARMED WINDOW (state.plan_loop): ``window_baseline_round`` +
``window_budget`` bound the threshold/dry/streak triggers; ``rearm`` re-arms
with the human-granted review budget, ``re_scope`` re-arms with the charter
default and routes back to plan_pending with the human guidance projected into
the next plan spawn.
"""

from __future__ import annotations

import hashlib
import os
import sys
from typing import Any, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
for _p in (_ENGINE_KIT_DIR, os.path.join(_ENGINE_KIT_DIR, "orchestrator")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from orchestrator import loop_controller  # noqa: E402

try:
    from . import prompts, signoff, skills_select  # noqa: E402
    from .engine import (  # noqa: E402
        CHECKPOINT_INFLIGHT_RECOVERY, EXIT_PAUSED, FlowEngine)
    from .ledger import (  # noqa: E402
        LEDGER_FILENAME, PHASE_PLAN_REVIEW, RoundLedger, verdict_sha256)
    from .state import (  # noqa: E402
        MUTATING_ROLES, ROLE_PLAN, ROLE_PLAN_REVIEW, STATE_DELIVER_PENDING,
        STATE_PLAN_PENDING, STATE_PLAN_REVIEW_PENDING,
        STATE_PLAN_SIGNOFF_PENDING, FlowHardFail, workspace_fingerprint)
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    import prompts  # noqa: E402
    import signoff  # noqa: E402
    import skills_select  # noqa: E402
    from engine import (  # noqa: E402
        CHECKPOINT_INFLIGHT_RECOVERY, EXIT_PAUSED, FlowEngine)
    from ledger import (  # noqa: E402
        LEDGER_FILENAME, PHASE_PLAN_REVIEW, RoundLedger, verdict_sha256)
    from state import (  # noqa: E402
        MUTATING_ROLES, ROLE_PLAN, ROLE_PLAN_REVIEW, STATE_DELIVER_PENDING,
        STATE_PLAN_PENDING, STATE_PLAN_REVIEW_PENDING,
        STATE_PLAN_SIGNOFF_PENDING, FlowHardFail, workspace_fingerprint)

CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE = "plan_review_nonconvergence"

DEFAULT_NONCONVERGENCE_THRESHOLD = 8
DRY_STOP_THRESHOLD = 2
P0_STREAK_ROUNDS = 3


def nonconvergence_threshold(charter: dict) -> int:
    """charter tooling.plan_review.nonconvergence_review_threshold (≥ 1);
    absent/malformed ⇒ the flow-loop.md default 8 (the validator owns the
    shape ERROR; the engine mirrors the chassis' lenient budget posture)."""
    raw = ((charter.get("tooling") or {}).get("plan_review")
           or {}).get("nonconvergence_review_threshold")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return DEFAULT_NONCONVERGENCE_THRESHOLD
    return raw


class PlanLoop:
    """The Cluster B handler bundle for one FlowEngine instance."""

    def __init__(self, engine: FlowEngine):
        self.engine = engine
        self._catalog: Optional[dict] = None
        self._overlay_cache: Optional[tuple[tuple[str, ...], dict]] = None

    # ------------------------------------------------------------------ #
    # Shared plumbing.
    # ------------------------------------------------------------------ #
    def catalog(self) -> dict:
        if self._catalog is None:
            self._catalog = skills_select.load_catalog()
        return self._catalog

    def ledger_path(self) -> str:
        return os.path.join(self.engine.run_dir, LEDGER_FILENAME)

    def load_ledger(self) -> RoundLedger:
        return RoundLedger.load_or_create(
            self.ledger_path(), self.engine.flow_id,
            schema=(self.engine.schemas or {}).get("round_ledger"))

    def save_ledger(self, led: RoundLedger) -> None:
        led.save(self.ledger_path(),
                 schema=(self.engine.schemas or {}).get("round_ledger"))

    def plan_state(self) -> dict:
        """state.plan_loop, initialized on first touch (armed window at the
        charter default budget from round 0). ``reviews_committed`` is the
        STATE-side committed review-round counter: it moves atomically with
        each review transition, so ledger rounds past it are provably an
        uncommitted fold from a crashed step (rewound), while rounds AT it are
        committed history a rearm re-entry must never drop."""
        st = self.engine.state
        if st.plan_loop is None:
            st.plan_loop = {
                "rounds_since_new_finding": 0,
                "window_baseline_round": 0,
                "window_budget": nonconvergence_threshold(self.engine.charter),
                "reviews_committed": 0,
            }
        return st.plan_loop

    def _requirement_markdown(self) -> str:
        st = self.engine.state
        snap = st.requirement_snapshot or {}
        path = os.path.join(self.engine.run_dir, snap.get("path", ""))
        if not os.path.isfile(path):
            raise FlowHardFail("requirement snapshot missing from the run "
                               "home", state=st.state)
        with open(path, "rb") as fh:
            content = fh.read()
        if hashlib.sha256(content).hexdigest() != snap.get("sha256"):
            raise FlowHardFail(
                "requirement snapshot content no longer matches its recorded "
                "sha256 (run-home tamper; fail-closed)", state=st.state)
        return content.decode("utf-8", "replace")

    def _plan_doc_dir(self) -> str:
        return os.path.join(self.engine.repo_dir, "docs", "plans",
                            self.engine.flow_id)

    def _read_plan_doc(self) -> str:
        st = self.engine.state
        rel = (st.plan_doc or {}).get("path")
        if not rel:
            raise FlowHardFail("no PLAN document recorded in state",
                               state=st.state)
        path = os.path.join(self.engine.repo_dir, rel)
        if not os.path.isfile(path):
            raise FlowHardFail(f"PLAN document missing at {rel!r}",
                               state=st.state)
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()

    # ------------------------------------------------------------------ #
    # Spawn charter provider (accepted skill grants → overlay; never qa).
    # ------------------------------------------------------------------ #
    def charter_for_spawn(self, charter_key: str) -> dict:
        st = self.engine.state
        accepted = tuple((st.skill_grant or {}).get("accepted") or []) \
            if st is not None else ()
        if not accepted or charter_key not in \
                skills_select.GRANT_TARGET_CHARTER_KEYS:
            return self.engine.charter
        if self._overlay_cache is None or self._overlay_cache[0] != accepted:
            self._overlay_cache = (accepted, skills_select.build_overlay_charter(
                self.engine.charter, list(accepted)))
        return self._overlay_cache[1]

    # ------------------------------------------------------------------ #
    # plan_pending — spawn flow_plan (R1 draft / RN revise), materialize the
    # PLAN doc, validate requested skills, feed the scope manifest.
    # ------------------------------------------------------------------ #
    def step_plan(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        round_n = st.plan_round + 1
        led = self.load_ledger()
        pl = self.plan_state()
        mission = (eng.charter.get("mission") or {})
        requirement_md = self._requirement_markdown()
        cat_index = skills_select.catalog_index(self.catalog())
        rejected = list((st.skill_grant or {}).get("rejected") or [])
        guidance = str(pl.get("re_scope_guidance") or "")

        if round_n == 1:
            prompt = prompts.project_plan_prompt(
                flow_id=eng.flow_id, mission=mission,
                requirement_markdown=requirement_md, round_number=1,
                catalog_index=cat_index, rejected_skills=rejected)
        else:
            current_plan = self._read_plan_doc()
            review_ref = pl.get("last_review_verdict") or {}
            verdict_path = os.path.join(eng.run_dir, review_ref.get("path", ""))
            if not review_ref or not os.path.isfile(verdict_path):
                raise FlowHardFail(
                    "revision round without the latest plan-review verdict on "
                    "record (fail-closed)", state=st.state)
            with open(verdict_path, "rb") as fh:
                verdict_bytes = fh.read()
            if hashlib.sha256(verdict_bytes).hexdigest() != \
                    review_ref.get("sha256"):
                raise FlowHardFail(
                    "recorded plan-review verdict transcript no longer matches "
                    "its sha256 (tamper; fail-closed)", state=st.state)
            prompt = prompts.project_plan_prompt(
                flow_id=eng.flow_id, mission=mission,
                requirement_markdown=requirement_md, round_number=round_n,
                catalog_index=cat_index,
                current_plan_markdown=current_plan,
                latest_review_verdict_json=verdict_bytes.decode(
                    "utf-8", "replace"),
                round_history_md=led.render_for_prompt(PHASE_PLAN_REVIEW),
                re_scope_guidance=guidance,
                rejected_skills=rejected,
                locked_decisions=list(
                    led.scope_manifest.get("locked_decisions") or []))

        verdict = eng._spawn(ROLE_PLAN, prompt, "plan")

        if int(verdict.get("round", -1)) != round_n:
            raise eng._gate_hard_fail(
                f"plan verdict reports round {verdict.get('round')!r} but the "
                f"engine is at plan round {round_n} (self-report mismatch)",
                st.state)
        # RN coverage cross-check: every OPEN ledger finding needs a written
        # response in the revision (the schema documents it; the engine
        # enforces it — PLAN §4.3).
        if round_n > 1:
            open_ids = {f.id for f in led.open_findings(PHASE_PLAN_REVIEW)}
            responded = {str(r.get("finding_id"))
                         for r in (verdict.get("responses_to_findings") or [])}
            missing = sorted(open_ids - responded)
            if missing:
                raise eng._gate_hard_fail(
                    f"plan revision round {round_n} carries no response for "
                    f"open finding(s) {', '.join(missing)} "
                    f"(responses_to_findings coverage; fail-closed)", st.state)

        # ENGINE materializes the plan document (the agent is read-only).
        # The exact engine-materialized file set is recorded WITH per-file
        # shas (verification C-P1-2): the deliver-entry audit commit later
        # commits EXACTLY this set, every sha re-verified — anything else
        # under docs/plans/<flow_id>/ is foreign dirt, never absorbed into an
        # engine-signed commit.
        plan_md = str(verdict["plan_markdown"])
        doc_dir = self._plan_doc_dir()
        os.makedirs(doc_dir, exist_ok=True)
        content = plan_md.encode("utf-8")
        sha = hashlib.sha256(content).hexdigest()
        files = dict((st.plan_doc or {}).get("files") or {})
        for fname in ("PLAN.md", f"PLAN.v{round_n}.md"):
            with open(os.path.join(doc_dir, fname), "wb") as fh:
                fh.write(content)
            files["/".join(("docs", "plans", eng.flow_id, fname))] = sha
        rel = os.path.join("docs", "plans", eng.flow_id, "PLAN.md")
        st.plan_doc = {"path": rel, "sha256": sha, "version": round_n,
                       "files": files}
        eng._audit("plan_doc_written", {
            "round": round_n, "path": rel, "sha256": sha,
            "version_path": os.path.join("docs", "plans", eng.flow_id,
                                         f"PLAN.v{round_n}.md")})

        # Skill self-selection (fail-closed; cumulative; audited). The cap is
        # enforced against the CUMULATIVE grant set (verification P1): ids
        # already granted in earlier rounds count toward the cap, so
        # successive rounds cannot ratchet past MAX_PLAN_REQUESTED_SKILLS.
        requested = verdict.get("requested_skills") or []
        grant = st.skill_grant or {"requested": [], "accepted": [],
                                   "rejected": []}
        accepted_new, rejected_new = skills_select.validate_requested_skills(
            requested, self.catalog(), charter=eng.charter,
            already_accepted=grant["accepted"])
        for sid in requested if isinstance(requested, (list, tuple)) else []:
            sid = str(sid)
            if sid not in grant["requested"]:
                grant["requested"].append(sid)
        for sid in accepted_new:
            if sid not in grant["accepted"]:
                grant["accepted"].append(sid)
        known_rejected = {r.get("id") for r in grant["rejected"]}
        for entry in rejected_new:
            if entry["id"] not in known_rejected:
                grant["rejected"].append(entry)
        if requested or st.skill_grant is not None:
            st.skill_grant = grant
            self._overlay_cache = None
            eng._audit("skill_grant", {
                "round": round_n,
                "requested": [str(s) for s in requested]
                if isinstance(requested, (list, tuple)) else [repr(requested)],
                "accepted": accepted_new,
                "rejected": rejected_new,
                "cumulative": {k: list(v) if isinstance(v, list) else v
                               for k, v in grant.items()},
            })

        # Scope manifest → ledger (locked decisions + scope envelopes).
        scope = verdict.get("scope") or {}
        led.set_scope_manifest(
            plan_sha256=sha,
            do_not_touch=list(scope.get("do_not_touch") or []),
            deliberately_not_delivered=list(
                scope.get("deliberately_not_delivered") or []),
            locked_decisions=list(verdict.get("locked_decisions") or []))
        self.save_ledger(led)

        if guidance:
            pl.pop("re_scope_guidance", None)  # one-shot: consumed this round
        st.plan_round = round_n
        st.state = STATE_PLAN_REVIEW_PENDING
        eng._save_state()
        return None

    # ------------------------------------------------------------------ #
    # plan_review_pending — spawn flow_plan_review, fold the round, decide.
    # ------------------------------------------------------------------ #
    def step_plan_review(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        if st.plan_round < 1:
            raise FlowHardFail("plan_review_pending before any plan round",
                               state=st.state)
        led = self.load_ledger()
        pl = self.plan_state()
        # Review rounds count INDEPENDENTLY of plan rounds (a rearm re-reviews
        # the SAME plan version as a new review round). round_n = the committed
        # counter + 1; ledger rounds PAST the committed counter are an
        # uncommitted fold from a crashed step (state.json is the atomic
        # authority) and are rewound before the re-run re-folds.
        committed = int(pl.get("reviews_committed", 0))
        round_n = committed + 1
        dropped = led.truncate_phase_rounds_from(PHASE_PLAN_REVIEW, round_n)
        if dropped:
            eng._audit("ledger_rewind", {
                "phase": PHASE_PLAN_REVIEW, "from_round": round_n,
                "dropped": dropped})
            self.save_ledger(led)

        plan_doc = st.plan_doc or {}
        prompt = prompts.project_plan_review_prompt(
            flow_id=eng.flow_id, round_number=round_n,
            plan_doc_path=str(plan_doc.get("path", "")),
            plan_doc_sha256=str(plan_doc.get("sha256", "")),
            plan_markdown=self._read_plan_doc(),
            round_history_md=(led.render_for_prompt(PHASE_PLAN_REVIEW)
                              if led.rounds_for(PHASE_PLAN_REVIEW) else ""),
            locked_decisions=list(
                led.scope_manifest.get("locked_decisions") or []))

        verdict = eng._spawn(ROLE_PLAN_REVIEW, prompt, "plan_review")
        seq = st.spawn_count
        transcript_rel = os.path.join(
            "audit", "transcripts", f"{seq:04d}__plan_review__output.json")

        if int(verdict.get("round", -1)) != round_n:
            raise eng._gate_hard_fail(
                f"plan-review verdict reports round {verdict.get('round')!r} "
                f"but the engine is at review round {round_n} "
                f"(self-report mismatch)", st.state)

        entry = led.add_round(
            phase=PHASE_PLAN_REVIEW, round_number=round_n,
            findings=list(verdict.get("findings") or []),
            reported_blocking_count=int(verdict.get("blocking_count", -1)),
            verdict_sha256=verdict_sha256(verdict))
        # ENGINE-DERIVED blocking count is the single authority (PLAN §4.4):
        # the self-report must match it, and the pass/fail decision must agree
        # with it — either mismatch is a gate failure, and the inconsistent
        # round is NEVER persisted into the ledger.
        if entry.reported_blocking_count != entry.derived_blocking_count:
            raise eng._gate_hard_fail(
                f"plan-review round {round_n}: self-reported blocking_count "
                f"{entry.reported_blocking_count} != engine-derived "
                f"{entry.derived_blocking_count} (findings are the authority; "
                f"fail-closed)", st.state)
        decision = str(verdict.get("decision"))
        if (decision == "pass") != (entry.derived_blocking_count == 0):
            raise eng._gate_hard_fail(
                f"plan-review round {round_n}: decision {decision!r} "
                f"contradicts the engine-derived open blocking count "
                f"{entry.derived_blocking_count} (pass ⟺ 0 open P0/P1)",
                st.state)
        self.save_ledger(led)

        with open(os.path.join(eng.run_dir, transcript_rel), "rb") as fh:
            transcript_sha = hashlib.sha256(fh.read()).hexdigest()
        pl["last_review_verdict"] = {"path": transcript_rel,
                                     "sha256": transcript_sha}
        pl["reviews_committed"] = round_n  # commits WITH the transition persist

        new_keys = led.new_finding_ids(PHASE_PLAN_REVIEW, round_n)
        if decision != "pass":
            pl["rounds_since_new_finding"] = (
                0 if new_keys else int(pl.get("rounds_since_new_finding", 0)) + 1)
        baseline = int(pl.get("window_baseline_round", 0))
        budget = int(pl.get("window_budget",
                            nonconvergence_threshold(eng.charter)))
        completed_in_window = len(led.rounds_for(PHASE_PLAN_REVIEW)) - baseline

        eng._audit("plan_review_round", {
            "round": round_n,
            "decision": decision,
            "derived_blocking_count": entry.derived_blocking_count,
            "reported_blocking_count": entry.reported_blocking_count,
            "new_finding_ids": new_keys,
            "rounds_since_new_finding": pl["rounds_since_new_finding"],
            "window": {"baseline": baseline, "budget": budget,
                       "completed": completed_in_window},
            "verdict_sha256": entry.verdict_sha256,
        })

        # Termination kernel: loop_controller.decide() (PLAN §2 reuse table).
        d = loop_controller.decide(loop_controller.LoopState(
            last_verdict=decision,
            fix_round=completed_in_window,
            max_fix_rounds=max(budget - 1, 0),
            findings_this_round=len(verdict.get("findings") or []),
            new_finding_keys=new_keys,
            rounds_since_new_finding=int(pl["rounds_since_new_finding"]),
            dry_stop_threshold=DRY_STOP_THRESHOLD,
        ))

        if d.action == loop_controller.ACTION_ADVANCE:
            st.state = STATE_PLAN_SIGNOFF_PENDING
            eng._save_state()
            return None

        if d.action == loop_controller.ACTION_HALT and \
                d.reason == loop_controller.REASON_MAX_ROUNDS:
            return self._fire_nonconvergence(
                led, round_n,
                trigger=(f"review-round threshold reached: "
                         f"{completed_in_window} review round(s) in the armed "
                         f"window ≥ budget {budget} without a PASS"))
        if d.action == loop_controller.ACTION_HALT and \
                d.reason == loop_controller.REASON_CONVERGED_DRY:
            return self._fire_nonconvergence(
                led, round_n,
                trigger=(f"dry-stop (contested): "
                         f"{pl['rounds_since_new_finding']} consecutive review "
                         f"round(s) with no NEW finding while still FAIL"))
        # Structural trigger outside decide()'s vocabulary (flow-loop.md #2):
        # the same P0 finding key open ≥ 3 consecutive review rounds.
        streak = led.p0_streak_ids(PHASE_PLAN_REVIEW, streak=P0_STREAK_ROUNDS,
                                   min_round_exclusive=baseline)
        if streak:
            return self._fire_nonconvergence(
                led, round_n,
                trigger=(f"same P0 finding key open {P0_STREAK_ROUNDS} "
                         f"consecutive review rounds: {', '.join(streak)}"))

        # CONTINUE → another plan revision round.
        st.state = STATE_PLAN_PENDING
        eng._save_state()
        return None

    def _fire_nonconvergence(self, led: RoundLedger, round_n: int,
                             *, trigger: str) -> int:
        # No pre-save: the counters + reviews_committed + the halt all commit
        # in _fire_checkpoint's SINGLE atomic persist — a crash before it
        # leaves the round un-committed (ledger rewound + re-folded on re-run,
        # the trigger re-fires), never a half-committed pause.
        eng = self.engine
        open_blocking = led.open_blocking_ids(PHASE_PLAN_REVIEW)
        path, _digest = eng._fire_checkpoint(
            CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE,
            context_md=(
                f"The plan ↔ plan-review loop did not converge after review "
                f"round {round_n}.\n\n"
                f"**Trigger**: {trigger}\n\n"
                f"Open blocking findings: "
                f"{', '.join(open_blocking) or '(none)'}\n\n"
                + led.render_for_prompt(PHASE_PLAN_REVIEW)),
            options_md=("- rearm (additional_reviews ≥ 1 — re-arm the loop "
                        "for N more review rounds)\n"
                        "- re_scope (rationale — back to plan with a human "
                        "scope correction)\n"
                        "- abort (rationale)"),
            resume_state=STATE_PLAN_REVIEW_PENDING,
            reason=f"plan_review_nonconvergence: {trigger}")
        eng._audit("plan_review_nonconvergence", {
            "round": round_n, "trigger": trigger,
            "open_blocking": open_blocking,
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    # ------------------------------------------------------------------ #
    # plan_signoff_pending — the blocking human gate (rc10).
    # ------------------------------------------------------------------ #
    def step_plan_signoff(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        status, reasons = signoff.plan_signoff_status(eng)
        if status == signoff.STATUS_SIGNED:
            doc = signoff.load_signoff(eng)
            eng._audit("plan_signoff_verified", {
                "effective_signoff_digest": signoff.effective_digest(doc),
                "signed_scope_hash": doc["signed_scope_hash"]})
            st.state = STATE_DELIVER_PENDING
            eng._save_state()
            return None
        plan_doc = st.plan_doc or {}
        reason_md = "\n".join(f"- {r}" for r in reasons)
        path, _digest = eng._fire_checkpoint(
            signoff.CHECKPOINT_PLAN_SIGNOFF,
            context_md=(
                f"Plan review PASSed — the flow is blocked on the HUMAN plan "
                f"signoff (`{status}`).\n\n"
                f"- PLAN: `{plan_doc.get('path')}` "
                f"(sha256 `{plan_doc.get('sha256')}`, "
                f"v{plan_doc.get('version')})\n"
                f"- requirement snapshot sha256: "
                f"`{(st.requirement_snapshot or {}).get('sha256')}`\n"
                f"- charter hash: `{eng.charter_hash}`\n\n"
                f"Status detail:\n{reason_md}\n\n"
                f"Sign via the flow CLI `--sign-plan` (computes + stamps the "
                f"flow-plan-signoff document), then `--resume` — the resume "
                f"path re-verifies freshness."),
            options_md=("- sign: flow CLI `--sign-plan --flow-id "
                        f"{eng.flow_id}` (then `--resume`)\n"
                        "- abort (decision file, rationale required)"),
            resume_state=STATE_PLAN_SIGNOFF_PENDING,
            reason=f"plan signoff pending (human gate; status {status})")
        eng._audit("plan_signoff_gate", {
            "status": status, "reasons": reasons,
            "checkpoint": os.path.relpath(path, eng.run_dir)})
        eng._save_state()
        return EXIT_PAUSED

    # ------------------------------------------------------------------ #
    # Decision appliers (mutate state ONLY — the journal machinery persists).
    # ------------------------------------------------------------------ #
    def apply_rearm(self, entry: Any) -> None:
        """plan_review_nonconvergence → rearm: re-arm the trigger window with
        the human-granted review budget and resume the review loop."""
        eng = self.engine
        pl = self.plan_state()
        grant = int((entry.decision.get("action") or {})
                    .get("additional_reviews", 0))
        if grant < 1:
            raise FlowHardFail("rearm decision without a positive "
                               "additional_reviews grant (fail-closed)")
        pl["window_baseline_round"] = int(pl.get("reviews_committed", 0))
        pl["window_budget"] = grant
        pl["rounds_since_new_finding"] = 0
        eng._resume_from_pause(entry)  # → plan_review_pending (the pause target)

    def apply_re_scope(self, entry: Any) -> None:
        """rearm's sibling: route back to plan_pending with the human's scope
        correction projected into the next plan spawn (bound at
        plan_review_nonconvergence AND deliver_gate_hard_fail).

        Like the Cluster C ``retry`` applier (verification C-P2-2), an OPEN
        mutating-role InFlightOp is RECONCILED first — a moved workspace
        refuses the re-scope and fires ``inflight_recovery`` instead (the
        same posture a cross-process resume would take), an identical
        fingerprint deliberately clears the dead attempt."""
        eng = self.engine
        st = eng.state
        rationale = str((entry.decision.get("action") or {})
                        .get("rationale", "")).strip()
        if not rationale:
            raise FlowHardFail("re_scope decision without a rationale "
                               "(fail-closed)")
        op = st.in_flight_op
        if op is not None:
            if op.role in MUTATING_ROLES:
                current = workspace_fingerprint(
                    eng.repo_dir, allow_detached=True)
                diff = current.diff(op.pre_spawn_fingerprint)
                if diff:
                    resume_target = ((st.halt or {}).get("halt_resume_state")
                                     or st.state)
                    eng._fire_checkpoint(
                        CHECKPOINT_INFLIGHT_RECOVERY,
                        context_md=(
                            f"A human `re_scope` decision was REFUSED: the "
                            f"interrupted mutating spawn `{op.attempt_id}` "
                            f"(role `{op.role}`) left the workspace MOVED "
                            f"since its pre-spawn fingerprint — re-scoping "
                            f"over unreviewed changes would launder them "
                            f"into the next plan epoch.\n\n"
                            + eng._fingerprint_diff_md(
                                op.pre_spawn_fingerprint, current, diff)),
                        options_md=("- respawn (confirm re-dispatch after "
                                    "reviewing the diff)\n"
                                    "- revert_and_resume (target "
                                    "fingerprint)\n"
                                    "- abort (rationale)"),
                        resume_state=resume_target,
                        reason=(f"re_scope refused: in-flight {op.role} "
                                f"spawn over a moved workspace "
                                f"({', '.join(diff)})"))
                    eng._audit("re_scope_refused_inflight", {
                        "attempt_id": op.attempt_id,
                        "role": op.role,
                        "fingerprint_diff": diff})
                    return
            st.in_flight_op = None  # identical / read-only ⇒ deliberate clear
        pl = self.plan_state()
        pl["window_baseline_round"] = int(pl.get("reviews_committed", 0))
        pl["window_budget"] = nonconvergence_threshold(eng.charter)
        pl["rounds_since_new_finding"] = 0
        pl["re_scope_guidance"] = rationale
        st.halt = None
        st.state = STATE_PLAN_PENDING


def wire(engine: FlowEngine) -> PlanLoop:
    """Register the Cluster B surface on a chassis instance: the three plan
    states, the rearm/re_scope appliers, the signoff freshness verifier, and
    the skill-grant charter-overlay provider. Returns the PlanLoop bundle."""
    loop = PlanLoop(engine)
    engine.register_handler(STATE_PLAN_PENDING, loop.step_plan)
    engine.register_handler(STATE_PLAN_REVIEW_PENDING, loop.step_plan_review)
    engine.register_handler(STATE_PLAN_SIGNOFF_PENDING, loop.step_plan_signoff)
    engine.register_decision_applier("rearm", loop.apply_rearm)
    engine.register_decision_applier("re_scope", loop.apply_re_scope)
    engine.set_signoff_freshness_check(signoff.freshness_check)
    engine.set_spawn_charter_provider(loop.charter_for_spawn)
    return loop


__all__ = [
    "CHECKPOINT_PLAN_REVIEW_NONCONVERGENCE",
    "DEFAULT_NONCONVERGENCE_THRESHOLD",
    "DRY_STOP_THRESHOLD",
    "P0_STREAK_ROUNDS",
    "nonconvergence_threshold",
    "PlanLoop",
    "wire",
]
