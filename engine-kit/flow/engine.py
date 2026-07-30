#!/usr/bin/env python3
"""flow.engine — the deterministic flow-mode chassis (flow-orchestration PLAN §4.1/§4.2/§4.4).

FlowEngine owns the DETERMINISTIC slice of the 4-agent flow chain: the 10-state
dict-dispatch machine, the uniform spawn boundary (adapter → schema-valid
verdict, AdapterError/invalid ⇒ hard fail, never permissive), transcripts,
checkpoints, the flow_id-scoped Audit Spine, the wall-clock budget guard, and
the three-phase DecisionJournal + effect-journal crash-safe human-decision
ingestion. The LOOP HANDLERS (plan_loop / qa_loop / deliver / triage / signoff)
are later clusters (B/C/D): they plug in via ``register_handler`` /
``register_decision_applier`` / ``register_effect_executor`` /
``set_signoff_freshness_check``; the chassis ships fail-closed stubs.

REUSE discipline (PLAN §2 decision 1): adapters / audit_log /
effective_role_config are imported; driver.py / campaign.py / run_loop.py are
NEVER imported — the two documented driver idioms (_write_transcript ~:858,
_write_checkpoint ~:901) are copied, condensed, and owned here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Optional

try:
    import yaml
except ImportError:  # pragma: no cover - import guard
    sys.stderr.write("flow.engine: PyYAML is required (pip install pyyaml)\n")
    raise

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover - import guard
    sys.stderr.write("flow.engine: jsonschema is required (pip install jsonschema)\n")
    raise

# Resolve engine-kit siblings (audit/, adapters/, effective_role_config) as bare
# imports regardless of the caller's cwd — same wiring as orchestrator/driver.py.
# engine-kit/flow/ itself is NOT put on sys.path (its generic module names —
# state/engine/cli — must never shadow anything globally); flow modules import
# package-relative, with a script-mode fallback below.
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
_AUDIT_DIR = os.path.join(_ENGINE_KIT_DIR, "audit")
for _p in (_ENGINE_KIT_DIR, _AUDIT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log as audit  # noqa: E402  (engine-kit/audit/audit_log.py)
import effective_role_config as effective_roles  # noqa: E402
from adapters import AdapterError  # noqa: E402

try:
    from .state import (  # noqa: E402  (engine-kit/flow/state.py)
        DETACHED,
        EFFECT_DONE,
        EFFECT_INTENT,
        FLOW_SPAWN_ROLES,
        MUTATING_ROLES,
        ORCHESTRATION_MODE_FLOW,
        PHASE_APPLIED,
        PHASE_CONSUMED,
        PHASE_VALIDATED,
        READ_ONLY_ROLES,
        ROLE_DELIVER,
        ROLE_PLAN,
        ROLE_PLAN_REVIEW,
        ROLE_QA,
        ROLE_TRIAGE,
        SAFE_FLOW_ID_RE,
        STATE_DELIVER_PENDING,
        STATE_DONE,
        STATE_HALTED,
        STATE_IDLE,
        STATE_PLAN_PENDING,
        STATE_PLAN_REVIEW_PENDING,
        STATE_PLAN_SIGNOFF_PENDING,
        STATE_QA_PENDING,
        STATE_SHIP_SIGNOFF_PENDING,
        STATE_TRIAGE_FIX_PENDING,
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
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from state import (  # noqa: E402  (engine-kit/flow/state.py)
    DETACHED,
    EFFECT_DONE,
    EFFECT_INTENT,
    FLOW_SPAWN_ROLES,
    MUTATING_ROLES,
    ORCHESTRATION_MODE_FLOW,
    PHASE_APPLIED,
    PHASE_CONSUMED,
    PHASE_VALIDATED,
    READ_ONLY_ROLES,
    ROLE_DELIVER,
    ROLE_PLAN,
    ROLE_PLAN_REVIEW,
    ROLE_QA,
    ROLE_TRIAGE,
    SAFE_FLOW_ID_RE,
    STATE_DELIVER_PENDING,
    STATE_DONE,
    STATE_HALTED,
    STATE_IDLE,
    STATE_PLAN_PENDING,
    STATE_PLAN_REVIEW_PENDING,
    STATE_PLAN_SIGNOFF_PENDING,
    STATE_QA_PENDING,
    STATE_SHIP_SIGNOFF_PENDING,
    STATE_TRIAGE_FIX_PENDING,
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

# Exit-code contract (PLAN §4.1 cli; matches run_loop's campaign codes).
EXIT_DONE = 0     # flow reached `done` (human shipped)
EXIT_ERROR = 1    # unexpected runtime error / unimplemented-cluster stub hit
EXIT_INVALID = 2  # invalid charter/state/schema (fail-closed)
EXIT_PAUSED = 10  # paused at a human checkpoint — resolve, then --resume
EXIT_ENDED = 11   # ended by a human abort / no_ship decision

#: Engine-runtime + budget checkpoint ids fired by the chassis itself
#: (process/flow-loop.md §4.3; budget_exceeded is the PLAN §4.2 any-state →
#: halted budget pause — v1 has no decision action bound to it, so it is a
#: human out-of-band pause, honestly not decision-resumable).
CHECKPOINT_MISSION_START = "mission_start"
CHECKPOINT_INFLIGHT_RECOVERY = "inflight_recovery"
CHECKPOINT_DELIVER_GATE_HARD_FAIL = "deliver_gate_hard_fail"
CHECKPOINT_BUDGET_EXCEEDED = "budget_exceeded"

#: verdict/ingestion schema files under schemas/flow/ (keyed by schema_key).
#: round_ledger + plan_signoff are document (not spawn) schemas — loaded here so
#: ledger.py / signoff.py validate against the SAME fail-closed authority.
FLOW_SCHEMA_FILES: dict[str, str] = {
    "plan": "flow-plan-verdict.schema.json",
    "plan_review": "flow-plan-review-verdict.schema.json",
    "deliver": "flow-deliver-verdict.schema.json",
    "qa": "flow-qa-verdict.schema.json",
    "triage": "flow-triage-verdict.schema.json",
    "checkpoint_decision": "flow-checkpoint-decision.schema.json",
    "state": "flow-state.schema.json",
    "round_ledger": "flow-round-ledger.schema.json",
    "plan_signoff": "flow-plan-signoff.schema.json",
}

#: spawn role → the charter tooling key its config/adapter routes under
#: (triage is the deliver role in triage mode — PLAN §5.1; skill grants apply
#: to deliver AND triage, never QA).
CHARTER_KEY_BY_ROLE: dict[str, str] = {
    ROLE_PLAN: "plan",
    ROLE_PLAN_REVIEW: "plan_review",
    ROLE_DELIVER: "deliver",
    ROLE_QA: "qa",
    ROLE_TRIAGE: "deliver",
}

_READ_ONLY_CHARTER_KEYS = ("plan", "plan_review")


def _find_schemas_dir(start: str = _ENGINE_KIT_DIR) -> Optional[str]:
    """Walk up from engine-kit/ to the repo's schemas/ dir (driver.py idiom)."""
    cur = start
    while True:
        cand = os.path.join(cur, "schemas")
        if os.path.isdir(cand):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def load_flow_schemas(schemas_dir: Optional[str] = None) -> dict[str, dict]:
    """Load the flow verdict/decision/state schemas — FAIL-CLOSED (a missing
    schema is a deployment fault, never a silently-skipped validation)."""
    base = schemas_dir or _find_schemas_dir()
    if not base:
        raise FlowHardFail("schemas/ directory not found at or above engine-kit/")
    flow_dir = os.path.join(base, "flow")
    out: dict[str, dict] = {}
    for key, fname in FLOW_SCHEMA_FILES.items():
        path = os.path.join(flow_dir, fname)
        if not os.path.isfile(path):
            raise FlowHardFail(f"flow schema missing: {path}")
        with open(path, "r", encoding="utf-8") as fh:
            out[key] = json.load(fh)
    return out


def validate_against(instance: Any, schema: dict) -> Optional[str]:
    """None iff ``instance`` validates; else the first error as one line.
    Pure — the flow twin of driver.validate_verdict (no driver import)."""
    if not isinstance(instance, dict):
        return f"not a JSON object (got {type(instance).__name__})"
    errors = sorted(Draft202012Validator(schema).iter_errors(instance),
                    key=lambda e: list(e.absolute_path))
    if not errors:
        return None
    e = errors[0]
    loc = ".".join(str(p) for p in e.absolute_path) or "<root>"
    return f"{loc}: {e.message}"


def compute_decision_digest(decision: dict) -> str:
    """sha256 over the canonical JSON of the decision WITHOUT its own
    ``decision_digest`` field — the self-integrity anchor a tampered decision
    file fails against."""
    basis = {k: v for k, v in decision.items() if k != "decision_digest"}
    return hashlib.sha256(
        audit.canonical_json(basis).encode("utf-8")).hexdigest()


def charter_content_hash(charter: dict) -> str:
    return hashlib.sha256(
        audit.canonical_json(charter).encode("utf-8")).hexdigest()


def _default_clock() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class FlowEngine:
    """Deterministic flow-mode outer loop (chassis).

    Parameters
    ----------
    charter:          parsed flow charter dict OR a path to the charter YAML.
                      MUST declare ``orchestration_mode: flow`` (fail-closed).
    repo_dir:         the adopter git repo the flow operates on (fingerprints,
                      deliver/qa workspaces).
    run_dir:          run-artifact home; default ``<repo>/.orchestrator/flow/<flow_id>/``.
    adapters:         {role -> Adapter} for plan/plan_review/deliver/qa (triage
                      routes through the deliver adapter). Built by the caller
                      (cli.build_flow_adapters; MockAdapter default).
    flow_id:          threads state, ledger, transcripts (safe-id validated).
    clock:            injectable () -> ISO-8601 str (tests pass a deterministic one).
    requirement_path: the requirement document to snapshot on a FRESH start.
    allow_real:       informational flag recorded on the Audit Spine (real
                      adapter I/O is separately gated by the adapters themselves).
    """

    def __init__(
        self,
        charter: Any,
        repo_dir: str,
        *,
        adapters: dict[str, Any],
        flow_id: str,
        run_dir: Optional[str] = None,
        clock: Optional[Callable[[], str]] = None,
        requirement_path: Optional[str] = None,
        allow_real: bool = False,
        schemas: Optional[dict[str, dict]] = None,
    ):
        if isinstance(charter, str):
            with open(charter, "r", encoding="utf-8") as fh:
                charter = yaml.safe_load(fh)
        if not isinstance(charter, dict):
            raise FlowHardFail("charter must be a mapping (parsed YAML object)")
        if charter.get("orchestration_mode") != ORCHESTRATION_MODE_FLOW:
            raise FlowHardFail(
                f"charter orchestration_mode="
                f"{charter.get('orchestration_mode')!r} — the flow engine "
                f"drives ONLY 'orchestration_mode: flow' charters (the legacy "
                f"delivery engine owns the rest; both-ways guard)")
        if not SAFE_FLOW_ID_RE.match(flow_id or ""):
            raise FlowHardFail(f"unsafe flow_id {flow_id!r} (letters/digits then "
                               f"[A-Za-z0-9._-], max 128)")
        if not os.path.isdir(repo_dir):
            raise FlowHardFail(f"repo_dir {repo_dir!r} is not a directory")
        self.charter = charter
        self.charter_hash = charter_content_hash(charter)
        self.repo_dir = os.path.abspath(repo_dir)
        self.flow_id = flow_id
        self.adapters = dict(adapters)
        self.clock = clock or _default_clock
        self.requirement_path = requirement_path
        self.allow_real = bool(allow_real)
        self.schemas = schemas or load_flow_schemas()

        self.run_dir = os.path.abspath(
            run_dir or os.path.join(self.repo_dir, ".orchestrator", "flow", flow_id))
        self.state_path = os.path.join(self.run_dir, "state.json")
        self.checkpoints_dir = os.path.join(self.run_dir, "checkpoints")
        self.consumed_dir = os.path.join(self.checkpoints_dir, "consumed")
        self.transcripts_dir = os.path.join(self.run_dir, "audit", "transcripts")
        self._ledger_path = os.path.join(
            self.run_dir, "audit", f"flow-{flow_id}.jsonl")

        self.state: Optional[FlowState] = None

        # ---- extension points (Clusters B/C/D plug in here) ---------------- #
        # State handlers: fn() -> Optional[int]; returning an int exits _drive
        # with that code, None keeps driving. Cluster A fully implements the
        # idle (mission_start) + terminal plumbing; the rest are fail-closed
        # stubs naming their owning cluster.
        self._handlers: dict[str, Callable[[], Optional[int]]] = {
            STATE_IDLE: self._step_idle,
            STATE_PLAN_PENDING: self._stub_handler(STATE_PLAN_PENDING, "B"),
            STATE_PLAN_REVIEW_PENDING: self._stub_handler(
                STATE_PLAN_REVIEW_PENDING, "B"),
            STATE_PLAN_SIGNOFF_PENDING: self._stub_handler(
                STATE_PLAN_SIGNOFF_PENDING, "B"),
            STATE_DELIVER_PENDING: self._stub_handler(STATE_DELIVER_PENDING, "C"),
            STATE_QA_PENDING: self._stub_handler(STATE_QA_PENDING, "D"),
            STATE_TRIAGE_FIX_PENDING: self._stub_handler(
                STATE_TRIAGE_FIX_PENDING, "D"),
            STATE_SHIP_SIGNOFF_PENDING: self._stub_handler(
                STATE_SHIP_SIGNOFF_PENDING, "D"),
        }
        # Decision-action appliers: fn(entry) mutates state for the `applied`
        # transition — MUST NOT save (the journal machinery owns the single
        # atomic persist). Cluster A wires the generic pause actions; the
        # richer kinds (rearm/re_scope/retry/arbitrate/ship/...) land with
        # their owning clusters — an unregistered kind is REFUSED at
        # validation time (fail-closed), before anything is journaled.
        self._decision_appliers: dict[str, Callable[[DecisionJournalEntry], None]] = {
            "proceed": self._apply_proceed,
            "abort": self._apply_abort,
            "respawn": self._apply_respawn,
            "revert_and_resume": self._apply_revert_and_resume,
        }
        # External-effect executors (R3 P0-4): kind -> fn(payload, pre_fp) ->
        # Optional[expected post WorkspaceFingerprint]. The journal machinery
        # records intent → executes → verifies the post fingerprint → commits
        # the transition. revert_and_resume's EXECUTOR (the actual git revert)
        # lands in Cluster D; the chassis fails closed until it registers.
        self._effect_executors: dict[
            str, Callable[[dict, WorkspaceFingerprint],
                          Optional[WorkspaceFingerprint]]] = {}
        #: Which action kinds carry an external effect (effect-journal REQUIRED;
        #: ingestion refuses these kinds until an executor is registered).
        self._effect_action_kinds: set[str] = {"revert_and_resume"}
        # Kind-specific PRE-JOURNAL decision validators (Cluster D): fn(decision)
        # raising FlowHardFail REFUSES the decision BEFORE anything is journaled
        # (e.g. the ship variant's five-binding verification — a mismatch must
        # be a clean refusal, never a validated-but-unappliable journal entry
        # that would re-raise on every later resume). Run AFTER every chassis
        # identity/pause check, immediately before phase 1.
        self._decision_validators: dict[str, Callable[[dict], None]] = {}
        # Signoff freshness verifier: fn(engine) raising FlowHardFail on stale
        # (Cluster B). Until wired, any post-signoff assertion fails CLOSED.
        self._signoff_freshness_check: Optional[
            Callable[["FlowEngine"], None]] = None
        # Hard-fail checkpoint context provider (Cluster C, verification
        # C-P1-1 part 2): fn(state) -> extra markdown appended to the
        # deliver_gate_hard_fail checkpoint body — e.g. the pending workspace
        # delta a failed deliver spawn left behind, so the human deciding
        # re_scope sees it. STRICTLY best-effort: a provider fault must never
        # mask the gate failure itself.
        self._hard_fail_context_provider: Optional[
            Callable[[str], str]] = None
        # Spawn charter provider (Cluster B skill grants): fn(charter_key) ->
        # the charter dict to resolve THAT role's effective skills against
        # (a deep-copied grant overlay — the signed self.charter is NEVER
        # mutated; its content hash is bound into resume + signoff freshness).
        # Routing (tools/sandbox/network) always reads the signed charter.
        self._spawn_charter_provider: Optional[Callable[[str], dict]] = None

    # ------------------------------------------------------------------ #
    # Extension-point registration (Clusters B/C/D).
    # ------------------------------------------------------------------ #
    def register_handler(self, state: str,
                         fn: Callable[[], Optional[int]]) -> None:
        self._handlers[state] = fn

    def register_decision_applier(
            self, kind: str,
            fn: Callable[[DecisionJournalEntry], None],
            *, external_effect: bool = False) -> None:
        """Register the `applied`-phase transition for one action kind. The
        applier mutates state ONLY — never saves (the journal machinery owns
        the single atomic persist); ``external_effect=True`` additionally
        requires an effect executor before the kind becomes ingestable.

        NOTE for Cluster C's ``retry`` applier (verification P2-3): after a
        MUTATING-role AdapterError the InFlightOp deliberately stays OPEN while
        the state is halted at deliver_gate_hard_fail, and
        ``_reconcile_in_flight`` does not run for halted states — so a retry
        applier MUST either reconcile the recorded pre-spawn fingerprint
        itself or explicitly clear ``state.in_flight_op`` (a deliberate
        abandon) before re-entering the dispatching state; otherwise the retry
        blind-respawns over a possibly-moved workspace."""
        self._decision_appliers[kind] = fn
        if external_effect:
            self._effect_action_kinds.add(kind)

    def register_effect_executor(
            self, kind: str,
            fn: Callable[[dict, WorkspaceFingerprint],
                         Optional[WorkspaceFingerprint]]) -> None:
        self._effect_action_kinds.add(kind)
        self._effect_executors[kind] = fn

    def register_decision_validator(
            self, kind: str, fn: Callable[[dict], None]) -> None:
        """Register a kind-specific PRE-JOURNAL validator: ``fn(decision)``
        raises FlowHardFail to refuse the decision fail-closed BEFORE it is
        journaled (Cluster D: ship binding verification, arbitrate coverage,
        allowlist-delta completeness, revert-target sanity)."""
        self._decision_validators[kind] = fn

    def set_signoff_freshness_check(
            self, fn: Callable[["FlowEngine"], None]) -> None:
        self._signoff_freshness_check = fn

    def set_hard_fail_context_provider(self, fn: Callable[[str], str]) -> None:
        """Register the best-effort extra-context renderer for
        deliver_gate_hard_fail checkpoint bodies (``fn(failing_state) -> md``;
        empty string ⇒ nothing appended). Cluster C wires the pending
        workspace-delta summary here."""
        self._hard_fail_context_provider = fn

    def set_spawn_charter_provider(self, fn: Callable[[str], dict]) -> None:
        """Register the per-spawn charter provider (Cluster B): ``fn(charter_key)``
        returns the charter to resolve the role's effective skill config against
        (e.g. the accepted-skill-grant overlay for plan/deliver — NEVER qa)."""
        self._spawn_charter_provider = fn

    # ------------------------------------------------------------------ #
    # Public entry points.
    # ------------------------------------------------------------------ #
    def run(self, resume: bool = False) -> int:
        """Drive the flow. Fresh start: requirement ingestion + mission_start
        BEFORE any spawn. Resume: refuse missing/non-flow state, verify the
        audit chain head, reconcile the decision journal + in-flight ops."""
        if resume:
            if self.state is None:
                self._resume_preflight()
        else:
            if os.path.exists(self.state_path):
                raise FlowHardFail(
                    f"run home {self.run_dir!r} already carries state.json — "
                    f"a fresh start would clobber a live flow; use --resume")
            self._fresh_start()
        return self._drive()

    def ingest_decision(self, decision_path: str) -> None:
        """Three-phase, crash-safe human-decision ingestion (PLAN §4.4 +
        flow-loop.md §4.3 decision protocol). Loads/reconciles state first when
        needed; every rejection is fail-closed BEFORE any journal write."""
        if self.state is None:
            self._resume_preflight()
        self._consume_decision(decision_path)

    # ------------------------------------------------------------------ #
    # Fresh start / resume.
    # ------------------------------------------------------------------ #
    def _fresh_start(self) -> None:
        if not self.requirement_path:
            raise FlowHardFail(
                "fresh start requires a requirement document "
                "(--requirement <file>) — PLAN §4.2 requirement ingestion")
        snapshot = self._ingest_requirement(self.requirement_path)
        self.state = FlowState(
            flow_id=self.flow_id,
            requirement_snapshot=snapshot,
            charter_hash=self.charter_hash,
            state=STATE_IDLE,
            budget={"wall_clock_started_at": self.clock()},
        )
        self._audit("flow_start", {
            "flow_id": self.flow_id,
            "charter_hash": self.charter_hash,
            "requirement_snapshot": snapshot,
            "allow_real": self.allow_real,
            "repo_dir": self.repo_dir,
        })
        self._save_state()

    def _ingest_requirement(self, requirement_path: str) -> dict:
        """Snapshot the requirement doc into the run home; ALL later
        projections/hashes use only the snapshot (mid-run edits to the source
        file never change the running authority — PLAN §4.2)."""
        if not os.path.isfile(requirement_path):
            raise FlowHardFail(
                f"requirement file not found: {requirement_path!r}")
        with open(requirement_path, "rb") as fh:
            content = fh.read()
        os.makedirs(self.run_dir, exist_ok=True)
        rel = "requirement.snapshot.md"
        with open(os.path.join(self.run_dir, rel), "wb") as fh:
            fh.write(content)
        return {"path": rel, "sha256": hashlib.sha256(content).hexdigest()}

    def _resume_preflight(self) -> None:
        st = load_state(self.state_path)  # refuses missing + non-flow (both-ways)
        err = validate_against(st.to_dict(), self.schemas["state"])
        if err is not None:
            raise FlowHardFail(
                f"persisted state.json violates flow-state.schema.json: {err}")
        if st.flow_id != self.flow_id:
            raise FlowHardFail(
                f"state.json flow_id {st.flow_id!r} ≠ engine flow_id "
                f"{self.flow_id!r} — wrong run home")
        if st.charter_hash != self.charter_hash:
            raise FlowHardFail(
                "charter content drifted since this flow started "
                f"(state {st.charter_hash[:12]}… vs live "
                f"{self.charter_hash[:12]}…) — refusing resume (fail-closed; "
                "a mid-run charter edit would silently change routing/budget)")
        self._verify_audit_chain(st)
        self.state = st
        self._audit("flow_resume", {"state": st.state,
                                    "spawn_count": st.spawn_count})
        self._save_state()  # commit the head through flow_resume (P2-7)
        self._reconcile_decision_journal()
        if self.state.state not in (STATE_HALTED, STATE_DONE):
            self._reconcile_in_flight()

    def _verify_audit_chain(self, st: FlowState) -> None:
        """Resume-time ledger verification: the hash chain must be intact AND
        the persisted ``audit_chain_head`` must be an event hash ON the chain
        (a prefix commitment — a foreign/rewritten ledger fails).

        HONEST WINDOW (verification P2-7): this is a MEMBERSHIP check, not a
        tail check. Events appended AFTER the last state persist (the engine
        commits the head with the next ``_save_state``; hard-fail/budget/resume
        paths save immediately after their trailing audit event to keep this
        window minimal) are not covered by any persisted commitment — their loss
        by truncation back to the saved head is undetectable IN PRINCIPLE (the
        commitment that would prove them is exactly what a crash prevented
        writing). A tolerant tail check cannot close this: the tolerance set
        (legitimate post-head events) and the undetectable set are the same.
        The chain itself still makes any INTERIOR tamper/truncation detectable."""
        if not os.path.isfile(self._ledger_path):
            raise FlowHardFail(
                f"audit ledger missing at {self._ledger_path!r} — a flow with "
                f"persisted state must carry its ledger (tamper signal)")
        res = audit.verify_chain(self._ledger_path)
        if not res.ok:
            raise FlowHardFail(f"audit chain verification failed: {res.render()}")
        if st.audit_chain_head:
            hashes = {e.get("hash") for e in audit.read_events(self._ledger_path)}
            if st.audit_chain_head not in hashes:
                raise FlowHardFail(
                    "state.json audit_chain_head is not part of this run's "
                    "audit chain — foreign/tampered ledger (fail-closed)")

    # ------------------------------------------------------------------ #
    # The dict-dispatch drive loop.
    # ------------------------------------------------------------------ #
    def _drive(self) -> int:
        assert self.state is not None
        while True:
            if self.state.state == STATE_DONE:
                return EXIT_DONE
            if self.state.state == STATE_HALTED:
                return self._halted_rc()
            if self._check_budget():
                continue  # budget checkpoint fired → state is now halted
            handler = self._handlers.get(self.state.state)
            if handler is None:
                raise FlowHardFail(
                    f"no handler registered for state {self.state.state!r}",
                    state=self.state.state)
            progress = (self.state.state, self.state.spawn_count,
                        len(self.state.decision_journal))
            try:
                rc = handler()
            except FlowHardFail as exc:
                if exc.checkpoint_path and self.state.state == STATE_HALTED:
                    continue  # checkpointed hard-fail == a recorded human pause
                raise
            if rc is not None:
                return rc
            if (self.state.state, self.state.spawn_count,
                    len(self.state.decision_journal)) == progress:
                raise FlowHardFail(
                    f"handler for state {progress[0]!r} made no progress "
                    f"(chassis guard against a silent spin)", state=progress[0])

    def _halted_rc(self) -> int:
        halt = self.state.halt if self.state else None
        if halt and halt.get("halt_resume_state"):
            return EXIT_PAUSED
        return EXIT_ENDED

    def _stub_handler(self, state: str, cluster: str) -> Callable[[], None]:
        def _stub() -> None:
            raise FlowHardFail(
                f"state {state!r} handler is not part of the Cluster A chassis "
                f"(lands in Cluster {cluster}); plug it in via "
                f"FlowEngine.register_handler({state!r}, fn)", state=state)
        return _stub

    # ------------------------------------------------------------------ #
    # idle → mission_start (the one fully-implemented pre-spawn step).
    # ------------------------------------------------------------------ #
    def _step_idle(self) -> None:
        assert self.state is not None
        snap = self.state.requirement_snapshot
        snap_path = os.path.join(self.run_dir, snap.get("path", ""))
        if not os.path.isfile(snap_path):
            raise FlowHardFail(
                f"requirement snapshot missing at {snap_path!r} — cannot open "
                f"the mission_start gate", state=STATE_IDLE)
        with open(snap_path, "rb") as fh:
            actual = hashlib.sha256(fh.read()).hexdigest()
        if actual != snap.get("sha256"):
            raise FlowHardFail(
                "requirement snapshot content no longer matches its recorded "
                "sha256 — the run-home authority was tampered with "
                "(fail-closed)", state=STATE_IDLE)
        # flow-loop.md §4.3 #1: fires as the idle → plan_pending precondition,
        # BEFORE the first spawn of any role.
        self._fire_checkpoint(
            CHECKPOINT_MISSION_START,
            context_md=(
                f"Flow `{self.flow_id}` is ready to start.\n\n"
                f"- requirement snapshot: `{snap['path']}` "
                f"(sha256 `{snap['sha256']}`)\n"
                f"- charter hash: `{self.charter_hash}`\n"
                f"- repo: `{self.repo_dir}`\n\n"
                f"No agent has been spawned yet."),
            options_md="- proceed\n- abort (rationale required)",
            resume_state=STATE_PLAN_PENDING,
            reason="mission_start human gate (before the first spawn)")

    # ------------------------------------------------------------------ #
    # Spawn boundary (condensed from driver.py:1044-1223 — no driver import).
    # ------------------------------------------------------------------ #
    def _spawn(self, role: str, prompt: str, schema_key: Optional[str]) -> dict:
        """Persist InFlightOp + spawn_count BEFORE spawning, transcript both
        sides, validate the verdict against the flow schema for ``schema_key``,
        audit. AdapterError / schema-invalid ⇒ gate_hard_fail — NEVER a
        permissive default."""
        assert self.state is not None
        if role not in FLOW_SPAWN_ROLES:
            raise FlowHardFail(f"unknown flow spawn role {role!r}", state=self.state.state)
        if role in MUTATING_ROLES:
            # Every post-signoff spawn re-verifies signoff freshness (PLAN §4.4);
            # mutating roles only exist post-signoff.
            self._assert_signoff_fresh()
        adapter = self.adapters.get(role)
        if adapter is None and role == ROLE_TRIAGE:
            adapter = self.adapters.get(ROLE_DELIVER)
        if adapter is None:
            raise self._gate_hard_fail(
                f"no adapter wired for role {role!r}", self.state.state)
        charter_key = CHARTER_KEY_BY_ROLE[role]
        routing = self._role_routing(charter_key)
        # E2E P0-3, fail-closed BEFORE the billable spawn: a claude_code
        # headless session auto-denies Bash unless the tool is explicitly
        # granted, and workspace_write only covers file edits — a WRITER role
        # (deliver/qa/triage) with an EMPTY tool grant structurally cannot
        # run its gates or commit; the real spawn can only end blocked.
        # Judgment recorded: REFUSE (not warn) — the refusal costs nothing,
        # the doomed spawn costs a real session.
        if (role in MUTATING_ROLES and adapter.harness == "claude_code"
                and not routing["tools"]):
            raise self._gate_hard_fail(
                f"charter tooling.{charter_key} grants NO tools for the "
                f"claude_code-backed writer role {role!r} — a headless "
                f"claude_code session auto-denies Bash without an explicit "
                f"grant (sandbox workspace_write covers only file edits), so "
                f"the writer cannot run gates or commit. Add e.g. "
                f"tooling.{charter_key}.tools: [Bash, Read, Edit, Write, "
                f"Glob, Grep] to the charter (REFUSED before the billable "
                f"spawn; fail-closed)", self.state.state)
        charter_for_role = self.charter
        if self._spawn_charter_provider is not None:
            charter_for_role = (self._spawn_charter_provider(charter_key)
                                or self.charter)
        try:
            effective = effective_roles.resolve_role_config(
                charter_for_role, charter_key)
        except effective_roles.EffectiveConfigError as exc:
            raise self._gate_hard_fail(
                f"effective role config for {role!r} failed: {exc}",
                self.state.state)
        # Track-1 §2.2 idiom (driver:1064): skill block + non-silent skip footer.
        prompt = (prompt + effective_roles.skill_prompt_block(effective)
                  + effective_roles.skill_skip_footer(effective))
        input_hash = "sha256:" + hashlib.sha256(
            (role + "\x00" + prompt).encode("utf-8")).hexdigest()[:16]

        # Pre-spawn workspace fingerprint: STRICT for mutating roles (a detached
        # HEAD must never become a trusted pre-spawn baseline — R3 P0-2);
        # read-only roles record leniently (the fingerprint is never asserted
        # for them — resume safe-respawns; the schema requires the field).
        try:
            fp = workspace_fingerprint(
                self.repo_dir, allow_detached=(role in READ_ONLY_ROLES))
        except FlowHardFail as exc:
            raise self._gate_hard_fail(
                f"pre-spawn workspace fingerprint for role {role!r} failed: "
                f"{exc.reason}", self.state.state)
        self.state.spawn_count += 1
        self.state.in_flight_op = InFlightOp(
            attempt_id=f"{self.flow_id}-a{self.state.spawn_count:04d}",
            role=role,
            pre_spawn_fingerprint=fp,
            started_at=self.clock(),
        )
        # PERSIST spawn_count + InFlightOp NOW: a crash mid-spawn must neither
        # rewind the transcript seq (clobber) nor hide the in-flight attempt.
        self._save_state()
        prompt_ref = self._write_transcript(
            self.state.spawn_count, role, "prompt", prompt)
        try:
            verdict = adapter.spawn(
                role, prompt, routing["tools"],
                self.schemas.get(schema_key, {}) if schema_key else {},
                connectors=routing["connectors"], sandbox=routing["sandbox"],
                network_access=routing["network_access"])
        except AdapterError as exc:
            # in_flight_op stays OPEN: a transport failure leaves it unknown
            # whether the workspace moved — resume reconciles by fingerprint.
            self._audit("spawn", audit.make_spawn_payload(
                role=role, harness=adapter.harness, provider=adapter.provider,
                model=adapter.model, input_hash=input_hash,
                verdict_ref="adapter_error", prompt_ref=prompt_ref,
                output_ref=None,
                prompt_bytes=len(prompt.encode("utf-8"))))
            raise self._gate_hard_fail(
                f"adapter for role {role!r} failed: {exc}", self.state.state)
        # Output transcript BEFORE validation so a schema-invalid verdict is
        # still captured for audit, not lost to the gate_hard_fail below.
        output_ref = self._write_transcript(
            self.state.spawn_count, role, "output", verdict)
        err = (validate_against(verdict, self.schemas[schema_key])
               if schema_key is not None else None)
        self._audit("spawn", audit.make_spawn_payload(
            role=role, harness=adapter.harness, provider=adapter.provider,
            model=adapter.model, input_hash=input_hash,
            verdict_ref=("artifact" if schema_key is None
                         else ("invalid" if err else "valid")),
            prompt_ref=prompt_ref, output_ref=output_ref,
            prompt_bytes=len(prompt.encode("utf-8"))))
        if err is not None:
            # The spawn CONCLUDED (output captured + audited): close the op so
            # the recorded hard-fail checkpoint — not a phantom in-flight
            # attempt — is the single truth about this failure.
            self.state.in_flight_op = None
            raise self._gate_hard_fail(
                f"{role} verdict failed schema validation "
                f"({FLOW_SCHEMA_FILES[schema_key]}): {err}", self.state.state)
        self.state.in_flight_op = None
        self._save_state()
        return verdict

    def _role_routing(self, charter_key: str) -> dict:
        """Condensed per-role routing read (tools/sandbox/connectors/network)
        straight off charter tooling — least-privilege defaults per role."""
        rc = (self.charter.get("tooling") or {}).get(charter_key) or {}
        raw_tools = rc.get("tools")
        if isinstance(raw_tools, dict):
            tools = [str(t) for t in (raw_tools.get("allow") or [])]
        elif isinstance(raw_tools, (list, tuple)):
            tools = [str(t) for t in raw_tools]
        else:
            tools = []
        default_sandbox = ("read_only" if charter_key in _READ_ONLY_CHARTER_KEYS
                           else "workspace_write")
        return {
            "tools": tools,
            "sandbox": str(rc.get("sandbox") or default_sandbox),
            "connectors": list(rc.get("connectors") or []),
            # FAIL-CLOSED literal-True check (driver idiom): a truthy non-bool
            # must never silently grant network.
            "network_access": rc.get("network_access") is True,
        }

    # ------------------------------------------------------------------ #
    # Transcripts + checkpoints (lifted driver idioms :858 / :901).
    # ------------------------------------------------------------------ #
    @staticmethod
    def _safe_path_component(s: Any) -> str:
        """Sanitize into ONE safe filename component (driver idiom): keep
        [A-Za-z0-9._-], replace the rest, drop leading dots — an LLM-sourced id
        must not traverse out of the run dir."""
        return re.sub(r"[^A-Za-z0-9._-]", "_", str(s)).lstrip(".") or "x"

    def _write_transcript(self, seq: int, role: str, kind: str,
                          content: Any) -> str:
        """Materialize one spawn-side artifact (the AS-DISPATCHED prompt or the
        captured model output) under run_dir/audit/transcripts/ and return its
        run-dir-relative path. seq (the persisted monotonic spawn_count) keys
        the filename so fix-round re-runs never clobber an earlier transcript."""
        safe_role = self._safe_path_component(role)
        if kind == "prompt":
            text = content if isinstance(content, str) else str(content)
            ext = "md"
        else:  # "output"
            if (isinstance(content, dict) and set(content) == {"artifact"}
                    and isinstance(content.get("artifact"), str)):
                text, ext = content["artifact"], "md"
            else:
                try:
                    text = json.dumps(content, indent=2, sort_keys=True,
                                      ensure_ascii=False)
                except (TypeError, ValueError):
                    text = repr(content)
                ext = "json"
        os.makedirs(self.transcripts_dir, exist_ok=True)
        fname = f"{seq:04d}__{safe_role}__{kind}.{ext}"
        path = os.path.join(self.transcripts_dir, fname)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return os.path.relpath(path, self.run_dir)

    def _write_checkpoint(self, checkpoint_id: str, context_md: str,
                          options_md: str, *, decision: str = "pending",
                          resolver: str = "null",
                          resolved_at: str = "null") -> str:
        """Write a human-readable checkpoint file (§4.2.3 shape, driver idiom).
        scope = flow_id (flow has no sub-sprint scopes). Audited."""
        ts = self.clock()
        safe_ts = ts.replace(":", "").replace("-", "").replace("T", "-")
        safe_ts = safe_ts.split(".")[0].rstrip("Z")
        fname = (f"{safe_ts}__{self._safe_path_component(checkpoint_id)}"
                 f"__{self._safe_path_component(self.flow_id)}.md")
        os.makedirs(self.checkpoints_dir, exist_ok=True)
        path = os.path.join(self.checkpoints_dir, fname)
        decision_section = (
            "<human writes; flow engine ingests via --decision>\n"
            if decision == "pending"
            else "<engine auto-resolved; recorded above>\n"
        )
        body = (
            "---\n"
            f"checkpoint_id: {checkpoint_id}\n"
            f"scope: {self.flow_id}\n"
            f"emitted_at: {ts}\n"
            f"decision: {decision}\n"
            f"resolved_at: {resolved_at}\n"
            f"resolver: {resolver}\n"
            "---\n\n"
            "# Context\n"
            f"{context_md}\n\n"
            "# Options\n"
            f"{options_md}\n\n"
            "# Decision (human fills)\n"
            f"{decision_section}"
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        self._audit("checkpoint_emitted",
                    {"checkpoint_id": checkpoint_id, "scope": self.flow_id,
                     "path": os.path.relpath(path, self.run_dir)})
        return path

    def _fire_checkpoint(self, checkpoint_id: str, context_md: str,
                         options_md: str, *, resume_state: str,
                         reason: str = "") -> tuple[str, str]:
        """Emit a checkpoint file, bind its INSTANCE digest into state.halt
        (what a flow-checkpoint-decision must match), set halted, persist.
        Returns (path, digest)."""
        assert self.state is not None
        path = self._write_checkpoint(checkpoint_id, context_md, options_md)
        with open(path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        # E2E P1-6: append the DECISION-AUTHORING aid the runbooks promise —
        # the instance digest, a ready-to-fill decision-file skeleton, and
        # the decision_digest recipe. Appended AFTER hashing: the instance
        # digest (the binding authority, recorded in state.halt) covers the
        # content ABOVE the marker; nothing ever re-hashes the file.
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(self._decision_authoring_md(checkpoint_id, digest))
        self.state.halt = {
            "checkpoint_id": checkpoint_id,
            "checkpoint_digest": digest,
            "checkpoint_path": os.path.relpath(path, self.run_dir),
            "reason": reason or checkpoint_id,
            "halt_resume_state": resume_state,
        }
        self.state.state = STATE_HALTED
        self._save_state()
        return path, digest

    def _decision_authoring_md(self, checkpoint_id: str, digest: str) -> str:
        """The engine-appended decision-authoring section of a checkpoint md
        (E2E P1-6): instance digest + a fill-in decision skeleton + the exact
        decision_digest recipe (matches ``compute_decision_digest`` /
        ``audit.canonical_json``: sorted keys, compact separators)."""
        skeleton = json.dumps({
            "schema": "flow-checkpoint-decision@1",
            "flow_id": self.flow_id,
            "checkpoint_id": checkpoint_id,
            "checkpoint_digest": digest,
            "action": {"kind": "<kind — see Options above; some kinds need "
                               "more fields, see the decision schema>"},
            "signer": "<your name>",
            "signed_at": "<ISO-8601, e.g. 2026-01-01T00:00:00Z>",
            "decision_digest": "<run the recipe below>",
        }, indent=2, ensure_ascii=False)
        recipe = (
            "python3 -c \"import json,hashlib,sys; "
            "d=json.load(open(sys.argv[1])); "
            "d.pop('decision_digest',None); "
            "print(hashlib.sha256(json.dumps(d,sort_keys=True,"
            "separators=(',',':')).encode()).hexdigest())\" decision.json")
        return (
            "\n# Decision authoring (engine-appended AFTER digest "
            "computation — the\n"
            "# instance digest below covers the content ABOVE this "
            "section)\n\n"
            f"checkpoint instance digest: `{digest}`\n\n"
            "Decision-file skeleton (fill `action`, then stamp "
            "`decision_digest`):\n\n"
            "```json\n" + skeleton + "\n```\n\n"
            "decision_digest recipe — sha256 over the canonical JSON "
            "(sorted keys,\ncompact separators) of the decision WITHOUT its "
            "decision_digest field:\n\n"
            "```bash\n" + recipe + "\n```\n\n"
            "Then ingest: flow CLI `--decision decision.json`.\n")

    def _gate_hard_fail(self, reason: str, state: str) -> FlowHardFail:
        """Deterministic-gate failure → the deliver_gate_hard_fail checkpoint
        (flow-loop.md §4.3 #6: retry / re_scope / abort are the human actions)
        + halted + audit; returns the carrying error for the caller to raise.
        halt_resume_state = the state that failed, so a human `retry` decision
        re-enters exactly there."""
        assert self.state is not None
        # E2E P2: this checkpoint id is the SHARED spawn/eval hard-fault gate
        # for every flow role — name the actually-faulted stage prominently
        # so a qa/triage/plan fault is never misread as a deliver fault.
        context_md = (
            f"**Faulted stage**: `{state}` (this checkpoint id is the shared "
            f"spawn/eval hard-fault gate — the stage named here is what "
            f"actually faulted; `retry` re-enters it).\n\n"
            f"Deterministic gate failed in state `{state}`:\n\n> {reason}")
        if self._hard_fail_context_provider is not None:
            try:
                extra = str(self._hard_fail_context_provider(state) or "")
            except Exception:  # noqa: BLE001 - context is best-effort ONLY:
                extra = ""     # its fault must never mask the gate failure
            if extra:
                context_md += "\n\n" + extra
        path, _digest = self._fire_checkpoint(
            CHECKPOINT_DELIVER_GATE_HARD_FAIL,
            context_md=context_md,
            options_md="- retry\n- re_scope (rationale)\n- abort (rationale)",
            resume_state=state,
            reason=reason)
        self._audit("gate_hard_fail",
                    {"state": state, "reason": reason,
                     "checkpoint": os.path.relpath(path, self.run_dir)})
        # Commit the chain head THROUGH the trailing audit event (P2-7: keep
        # the membership-check window to genuine crash races only).
        self._save_state()
        return FlowHardFail(reason, state=state,
                            checkpoint_id=CHECKPOINT_DELIVER_GATE_HARD_FAIL,
                            checkpoint_path=path)

    # ------------------------------------------------------------------ #
    # Audit + persistence + budget.
    # ------------------------------------------------------------------ #
    def _audit(self, type: str, payload: Any) -> dict:
        event = audit.append_event(self.flow_id, type, payload,
                                   ts=self.clock(), path=self._ledger_path)
        if self.state is not None:
            self.state.audit_chain_head = event["hash"]
        return event

    def _save_state(self) -> None:
        assert self.state is not None
        # Stamp updated_at BEFORE the contract check (it is a required field),
        # then persist with the same tick.
        now = self.clock()
        self.state.updated_at = now
        # Fail-closed contract check: a chassis bug must not PERSIST an
        # out-of-contract state (the schema is the G1-delivered authority).
        err = validate_against(self.state.to_dict(), self.schemas["state"])
        if err is not None:
            raise FlowHardFail(
                f"refusing to persist a state that violates "
                f"flow-state.schema.json: {err}", state=self.state.state)
        save_state(self.state, self.state_path, now=now)

    def _check_budget(self) -> bool:
        """Wall-clock budget guard (injected clock). Exceeded → budget
        checkpoint + HALTED, returns True. Absent/malformed cap ⇒ no check
        (matches the legacy engine's lenient budget-shape posture)."""
        assert self.state is not None
        max_min = (self.charter.get("budget") or {}).get("max_wall_clock_minutes")
        if isinstance(max_min, bool) or not isinstance(max_min, int) or max_min < 1:
            return False
        started = (self.state.budget or {}).get("wall_clock_started_at")
        if not started:
            return False
        try:
            elapsed_min = (
                _parse_ts(self.clock()) - _parse_ts(started)
            ).total_seconds() / 60.0
        except ValueError as exc:
            raise FlowHardFail(f"unparseable budget timestamps: {exc}",
                               state=self.state.state)
        if elapsed_min <= max_min:
            return False
        current = self.state.state
        self._fire_checkpoint(
            CHECKPOINT_BUDGET_EXCEEDED,
            context_md=(
                f"Wall-clock budget exceeded: {elapsed_min:.1f} min elapsed > "
                f"budget.max_wall_clock_minutes {max_min} (started "
                f"{started}).\nThe flow halted in state `{current}`."),
            options_md=("- out-of-band human review (v1 binds no decision "
                        "action to a budget halt)"),
            resume_state=current,
            reason=f"wall-clock budget exceeded in state {current!r}")
        self._audit("budget_exceeded",
                    {"state": current, "elapsed_minutes": round(elapsed_min, 1),
                     "max_wall_clock_minutes": max_min})
        self._save_state()  # commit the head through the trailing event (P2-7)
        return True

    def _assert_signoff_fresh(self) -> None:
        """Signoff freshness hook (PLAN §4.4): called before every post-signoff
        spawn/eval/terminal transition. The full recompute-and-compare verifier
        lands in Cluster B (set_signoff_freshness_check); until then a flow
        that HAS a signoff fails CLOSED, and a pre-signoff flow has nothing to
        verify."""
        if self._signoff_freshness_check is not None:
            self._signoff_freshness_check(self)
            return
        if self.state is not None and self.state.signoff_ref is not None:
            raise FlowHardFail(
                "a plan signoff exists but no freshness verifier is wired "
                "(lands in Cluster B) — refusing the post-signoff operation "
                "(fail-closed)", state=self.state.state)

    # ------------------------------------------------------------------ #
    # Decision ingestion (three-phase DecisionJournal + effect journal).
    # ------------------------------------------------------------------ #
    def _consume_decision(self, decision_path: str) -> None:
        assert self.state is not None
        if not os.path.isfile(decision_path):
            raise FlowHardFail(f"decision file not found: {decision_path!r}")
        try:
            with open(decision_path, "r", encoding="utf-8") as fh:
                decision = yaml.safe_load(fh)  # YAML superset — JSON also parses
        except yaml.YAMLError as exc:
            raise FlowHardFail(f"decision file is not valid JSON/YAML: {exc}")
        err = validate_against(decision, self.schemas["checkpoint_decision"])
        if err is not None:
            raise FlowHardFail(
                f"decision rejected — flow-checkpoint-decision schema: {err}")
        expected = compute_decision_digest(decision)
        if decision.get("decision_digest") != expected:
            raise FlowHardFail(
                "decision rejected — decision_digest does not match the "
                "decision content (tampered or mis-authored)")
        if decision.get("flow_id") != self.flow_id:
            raise FlowHardFail(
                f"decision rejected — flow_id {decision.get('flow_id')!r} is "
                f"not this flow ({self.flow_id!r})")
        for entry in self.state.decision_journal:
            if entry.decision_digest == expected:
                raise FlowHardFail(
                    "decision rejected — this decision_digest was already "
                    "ingested (duplicate consumption refused)")
        halt = self.state.halt
        if not halt:
            raise FlowHardFail(
                "decision rejected — no checkpoint is currently pending on "
                "this flow")
        if decision.get("checkpoint_id") != halt.get("checkpoint_id"):
            raise FlowHardFail(
                f"decision rejected — targets checkpoint "
                f"{decision.get('checkpoint_id')!r} but the live pause is "
                f"{halt.get('checkpoint_id')!r}")
        if decision.get("checkpoint_digest") != halt.get("checkpoint_digest"):
            raise FlowHardFail(
                "decision rejected — checkpoint INSTANCE digest mismatch "
                "(stale decision authored against a different pause)")
        kind = (decision.get("action") or {}).get("kind")
        if kind not in self._decision_appliers:
            raise FlowHardFail(
                f"decision action kind {kind!r} has no registered applier in "
                f"this build (lands with its owning cluster B/C/D) — refusing "
                f"BEFORE journaling (fail-closed)")
        if kind in self._effect_action_kinds and kind not in self._effect_executors:
            raise FlowHardFail(
                f"decision action kind {kind!r} carries an external effect but "
                f"no effect executor is registered (lands in Cluster D) — "
                f"refusing BEFORE journaling (fail-closed)")
        kind_validator = self._decision_validators.get(kind)
        if kind_validator is not None:
            # Kind-specific pre-journal verification (Cluster D) — a raise here
            # is a clean refusal: nothing journaled, the pause stays live.
            kind_validator(decision)
        # ---- phase 1: validated (full decision content journaled + audited) --
        entry = DecisionJournalEntry(
            decision_digest=expected,
            checkpoint_id=str(decision["checkpoint_id"]),
            checkpoint_digest=str(decision["checkpoint_digest"]),
            phase=PHASE_VALIDATED,
            decision=decision,
        )
        self.state.decision_journal.append(entry)
        self._audit("decision_validated", {
            "checkpoint_id": entry.checkpoint_id,
            "checkpoint_digest": entry.checkpoint_digest,
            "decision_digest": entry.decision_digest,
            "action_kind": kind,
            "signer": decision.get("signer"),
            "decision": decision,
        })
        self._save_state()
        # ---- phases 2+3 -------------------------------------------------- --
        self._apply_journal_entry(entry, source_path=decision_path)

    def _apply_journal_entry(self, entry: DecisionJournalEntry,
                             source_path: Optional[str] = None) -> None:
        """Drive one journal entry from its current phase to consumed. Also the
        RESUME reconciliation path (source_path None after a crash — the
        journaled decision content is the authority)."""
        assert self.state is not None
        kind = str((entry.decision.get("action") or {}).get("kind"))
        if entry.phase == PHASE_VALIDATED:
            if not self._drive_effects(entry):
                return  # half-done external effect → inflight_recovery pause
            applier = self._decision_appliers.get(kind)
            if applier is None:
                raise FlowHardFail(
                    f"journaled decision action kind {kind!r} has no registered "
                    f"applier — cannot reconcile (register the owning cluster's "
                    f"applier, then resume)")
            applier(entry)
            entry.phase = PHASE_APPLIED
            self._audit("decision_applied", {
                "checkpoint_id": entry.checkpoint_id,
                "decision_digest": entry.decision_digest,
                "action_kind": kind,
                "new_state": self.state.state,
            })
            # The state transition, the effect-journal completion, and the
            # phase move land in ONE atomic persist (R2 P0-5).
            self._save_state()
        if entry.phase == PHASE_APPLIED:
            self._finalize_consumed(entry, source_path)

    def _drive_effects(self, entry: DecisionJournalEntry) -> bool:
        """External-effect machinery (R3 P0-4): record intent → execute →
        verify post fingerprint → (caller commits the transition). Returns
        False when a half-done effect escalated to inflight_recovery.

        Reconciliation by idempotency key + fingerprints: a `done` entry is
        skipped; an `intent` entry whose workspace still matches its recorded
        pre-fingerprint is REDONE; an `intent` entry over a moved workspace is
        HALF-DONE → human (never silently re-executed)."""
        assert self.state is not None
        kind = str((entry.decision.get("action") or {}).get("kind"))
        if kind not in self._effect_action_kinds:
            return True  # no external effect for this action kind
        eff = entry.effect_journal[-1] if entry.effect_journal else None
        if eff is not None and eff.status == EFFECT_DONE:
            return True  # done → skip (needs no executor)
        current = workspace_fingerprint(self.repo_dir, allow_detached=True)
        if eff is None or not current.diff(eff.pre_fingerprint):
            # about to EXECUTE (fresh intent) or REDO (intent, workspace still
            # at the recorded pre state) — only these paths need the executor.
            # Half-done detection below stays available even when the owning
            # cluster's executor is not wired (the human must still be told).
            executor = self._effect_executors.get(kind)
            if executor is None:
                raise FlowHardFail(
                    f"effect executor for action kind {kind!r} is not "
                    f"registered — cannot execute/reconcile its external "
                    f"effect (fail-closed)")
        if eff is None:
            eff = EffectJournalEntry(
                idempotency_key=f"{entry.decision_digest[:24]}:{kind}",
                action_kind=kind,
                payload=dict(entry.decision.get("action") or {}),
                pre_fingerprint=current,
                status=EFFECT_INTENT,
            )
            entry.effect_journal.append(eff)
            self._audit("effect_intent", {
                "idempotency_key": eff.idempotency_key,
                "action_kind": kind,
                "decision_digest": entry.decision_digest,
            })
            self._save_state()  # intent persisted BEFORE execution
        elif current.diff(eff.pre_fingerprint):
            diff = current.diff(eff.pre_fingerprint)
            # Verification P0: this branch runs while the state is (by
            # construction) HALTED at the pause the decision resolves — using
            # self.state.state here would clobber the ORIGINAL resume target
            # with the literal 'halted', making every later resolution of the
            # escalation dead-end as ENDED. Carry the LIVE pause's target
            # forward instead (fallback: the current state, for the defensive
            # no-pause case).
            escalation_resume = ((self.state.halt or {}).get("halt_resume_state")
                                 or self.state.state)
            self._fire_checkpoint(
                CHECKPOINT_INFLIGHT_RECOVERY,
                context_md=(
                    f"External effect `{kind}` (idempotency key "
                    f"`{eff.idempotency_key}`) was interrupted HALF-DONE: the "
                    f"workspace no longer matches the recorded pre-effect "
                    f"fingerprint.\n\n"
                    + self._fingerprint_diff_md(eff.pre_fingerprint, current, diff)),
                options_md=("- respawn (confirm re-execution)\n"
                            "- revert_and_resume (target fingerprint)\n"
                            "- abort (rationale)"),
                resume_state=escalation_resume,
                reason=f"half-done external effect {kind!r}")
            return False
        expected_post = executor(dict(eff.payload), eff.pre_fingerprint)
        post = workspace_fingerprint(self.repo_dir, allow_detached=True)
        if expected_post is not None and post.diff(expected_post):
            # Verification D-P1-1(b): the effect EXECUTED but did not land on
            # its declared target — that is a half-done external effect, and
            # it must stay RESUMABLE. The old _gate_hard_fail(...,
            # self.state.state) here ran while the state was (by
            # construction) HALTED at the pause being resolved, baking the
            # literal 'halted' into halt_resume_state — a human `retry` then
            # dead-ended as ENDED (rc11). Mirror the half-done branch above:
            # carry the LIVE pause's resume target forward and escalate to
            # inflight_recovery; the validated journal entry is orphaned by
            # the superseded pause and never re-driven.
            diff = post.diff(expected_post)
            escalation_resume = ((self.state.halt or {}).get(
                "halt_resume_state") or self.state.state)
            self._fire_checkpoint(
                CHECKPOINT_INFLIGHT_RECOVERY,
                context_md=(
                    f"External effect `{kind}` (idempotency key "
                    f"`{eff.idempotency_key}`) EXECUTED but the workspace "
                    f"does not match its declared target fingerprint — the "
                    f"target is not reproducible from here.\n\n"
                    + self._fingerprint_diff_md(expected_post, post, diff)),
                options_md=("- respawn (confirm re-entry after reviewing "
                            "the diff)\n"
                            "- revert_and_resume (a corrected target "
                            "fingerprint)\n"
                            "- abort (rationale)"),
                resume_state=escalation_resume,
                reason=(f"external effect {kind!r} post-fingerprint "
                        f"mismatch ({', '.join(diff)})"))
            self._audit("effect_post_mismatch", {
                "idempotency_key": eff.idempotency_key,
                "action_kind": kind,
                "decision_digest": entry.decision_digest,
                "fingerprint_diff": diff,
            })
            self._save_state()  # commit the head through the trailing event
            return False
        eff.status = EFFECT_DONE
        eff.post_fingerprint = post
        self._audit("effect_done", {
            "idempotency_key": eff.idempotency_key,
            "action_kind": kind,
            "decision_digest": entry.decision_digest,
        })
        # NOT saved here: the done-mark commits atomically WITH the state
        # transition in _apply_journal_entry's single applied-phase persist.
        return True

    def _finalize_consumed(self, entry: DecisionJournalEntry,
                           source_path: Optional[str]) -> None:
        """Phase 3 (cleanup only, idempotently redoable): the decision file
        moves into checkpoints/consumed/. After a crash the original path is
        unknown — the journaled content is materialized instead."""
        assert self.state is not None
        os.makedirs(self.consumed_dir, exist_ok=True)
        dest = os.path.join(self.consumed_dir, f"{entry.decision_digest}.json")
        if source_path and os.path.isfile(source_path):
            shutil.move(source_path, dest)
        elif not os.path.isfile(dest):
            with open(dest, "w", encoding="utf-8") as fh:
                json.dump(entry.decision, fh, indent=2, sort_keys=True)
        entry.phase = PHASE_CONSUMED
        self._audit("decision_consumed", {
            "checkpoint_id": entry.checkpoint_id,
            "decision_digest": entry.decision_digest,
            "consumed_path": os.path.relpath(dest, self.run_dir),
        })
        self._save_state()

    def _reconcile_decision_journal(self) -> None:
        """Resume-time crash recovery across the three phase boundaries:
        validated → re-drive effects + apply; applied → redo the (idempotent)
        consume cleanup; consumed → nothing.

        ORPHANED validated entries are never re-driven: a validated entry is
        actionable only while the pause it was authored against is still the
        LIVE pause (an interrupted apply leaves state.halt untouched, so the
        digests match). When the pause has been SUPERSEDED — e.g. a half-done
        effect escalated to a NEW inflight_recovery instance — re-driving the
        old entry would re-fire the escalation with a fresh instance digest on
        EVERY resume, invalidating whatever decision the human just authored
        against the live pause (an unresolvable flow). The orphan stays in the
        journal as an audit artifact; the human resolves the live pause with a
        fresh decision."""
        assert self.state is not None
        for entry in self.state.decision_journal:
            if entry.phase == PHASE_CONSUMED:
                continue
            if entry.phase == PHASE_VALIDATED:
                live_digest = (self.state.halt or {}).get("checkpoint_digest")
                if entry.checkpoint_digest != live_digest:
                    self._audit("decision_orphaned", {
                        "decision_digest": entry.decision_digest,
                        "checkpoint_id": entry.checkpoint_id,
                        "checkpoint_digest": entry.checkpoint_digest,
                        "live_checkpoint_digest": live_digest,
                    })
                    continue
            self._apply_journal_entry(entry, source_path=None)
            if self.state.state == STATE_HALTED:
                return  # a half-done effect escalated — stop reconciling

    # ------------------------------------------------------------------ #
    # In-flight spawn reconciliation (PLAN §4.2 Resume).
    # ------------------------------------------------------------------ #
    def _reconcile_in_flight(self) -> None:
        assert self.state is not None
        op = self.state.in_flight_op
        if op is None:
            return
        if op.role in READ_ONLY_ROLES:
            # Read-only roles never mutate the workspace: safe respawn (the
            # pending-state handler re-dispatches; the abandoned attempt's
            # transcript survives under its own seq).
            self._audit("inflight_respawn", {
                "attempt_id": op.attempt_id, "role": op.role,
                "mode": "read_only_safe_respawn"})
            self.state.in_flight_op = None
            self._save_state()
            return
        current = workspace_fingerprint(self.repo_dir, allow_detached=True)
        diff = current.diff(op.pre_spawn_fingerprint)
        if not diff:
            self._audit("inflight_respawn", {
                "attempt_id": op.attempt_id, "role": op.role,
                "mode": "fingerprint_identical_respawn"})
            self.state.in_flight_op = None
            self._save_state()
            return
        self._fire_checkpoint(
            CHECKPOINT_INFLIGHT_RECOVERY,
            context_md=(
                f"Resume found an UNCLOSED mutating spawn "
                f"`{op.attempt_id}` (role `{op.role}`, started "
                f"{op.started_at}) and the workspace fingerprint has moved "
                f"since the pre-spawn record.\n\n"
                + self._fingerprint_diff_md(
                    op.pre_spawn_fingerprint, current, diff)),
            options_md=("- respawn (confirm re-dispatch after reviewing the "
                        "diff)\n"
                        "- revert_and_resume (target fingerprint)\n"
                        "- abort (rationale)"),
            resume_state=self.state.state,
            reason=(f"in-flight {op.role} spawn with a moved workspace "
                    f"fingerprint ({', '.join(diff)})"))

    @staticmethod
    def _fingerprint_diff_md(pre: WorkspaceFingerprint,
                             cur: WorkspaceFingerprint,
                             diff: list[str]) -> str:
        lines = ["Fingerprint diff (recorded → current):", ""]
        for comp in diff:
            a, b = getattr(pre, comp), getattr(cur, comp)
            note = " (DETACHED HEAD)" if DETACHED in (a, b) else ""
            lines.append(f"- `{comp}`: `{a}` → `{b}`{note}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Cluster-A decision appliers (generic pause resolutions). Appliers
    # mutate state ONLY — the journal machinery owns the atomic persist.
    # ------------------------------------------------------------------ #
    def _apply_proceed(self, entry: DecisionJournalEntry) -> None:
        self._resume_from_pause(entry)

    def _apply_respawn(self, entry: DecisionJournalEntry) -> None:
        # Human confirmed re-dispatch: abandon the recorded attempt; the
        # re-entered pending state's handler spawns fresh.
        assert self.state is not None
        self.state.in_flight_op = None
        self._resume_from_pause(entry)

    def _apply_revert_and_resume(self, entry: DecisionJournalEntry) -> None:
        # The git revert itself ran as this entry's journaled external effect
        # (executor = Cluster D); here only the pause resolution remains.
        assert self.state is not None
        self.state.in_flight_op = None
        self._resume_from_pause(entry)

    def _apply_abort(self, entry: DecisionJournalEntry) -> None:
        assert self.state is not None
        rationale = str((entry.decision.get("action") or {}).get("rationale", ""))
        self.state.halt = {
            "checkpoint_id": entry.checkpoint_id,
            "checkpoint_digest": entry.checkpoint_digest,
            "reason": f"aborted by human decision: {rationale}",
            # empty ⇒ terminal (EXIT_ENDED), never re-entered.
            "halt_resume_state": "",
        }
        self.state.state = STATE_HALTED

    def _resume_from_pause(self, entry: DecisionJournalEntry) -> None:
        assert self.state is not None
        halt = self.state.halt or {}
        resume_state = halt.get("halt_resume_state")
        if not resume_state:
            raise FlowHardFail(
                f"decision {entry.decision_digest[:12]}… resolves checkpoint "
                f"{entry.checkpoint_id!r} but the pause carries no resumable "
                f"state (terminal halt)")
        self.state.halt = None
        self.state.state = resume_state
