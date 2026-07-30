#!/usr/bin/env python3
"""flow.state — flow-engine state constants + persistence (flow-orchestration PLAN §4.1/§4.2).

The serialized shape is the CONTRACT in ``schemas/flow/flow-state.schema.json``
(delivered + verified in cluster G1): ``FlowState.to_dict`` must round-trip that
schema exactly (``additionalProperties: false`` both ways), so every optional
field uses the conditional-emit idiom (emit only when set / non-default —
driver.py RunState style) and ``from_dict`` tolerates absence.

Also here: the ``workspace_fingerprint`` helper — the R3 P0-2 unified
baseline/fingerprint tuple ``head_oid + symbolic_ref`` PLUS content-hashes over
the index, tracked modifications, and untracked paths (R2 P0-2: HEAD-only would
mistake a dirty half-finished tree for untouched; OID-only is spoofable by
``git checkout --detach`` or a same-OID branch switch).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Any, Optional

# --------------------------------------------------------------------------- #
# The 10-state machine (flow-state.schema.json `state` enum, PLAN §4.2).
# --------------------------------------------------------------------------- #
STATE_IDLE = "idle"
STATE_PLAN_PENDING = "plan_pending"
STATE_PLAN_REVIEW_PENDING = "plan_review_pending"
STATE_PLAN_SIGNOFF_PENDING = "plan_signoff_pending"
STATE_DELIVER_PENDING = "deliver_pending"
STATE_QA_PENDING = "qa_pending"
STATE_TRIAGE_FIX_PENDING = "triage_fix_pending"
STATE_SHIP_SIGNOFF_PENDING = "ship_signoff_pending"
STATE_DONE = "done"
STATE_HALTED = "halted"

FLOW_STATES: tuple[str, ...] = (
    STATE_IDLE,
    STATE_PLAN_PENDING,
    STATE_PLAN_REVIEW_PENDING,
    STATE_PLAN_SIGNOFF_PENDING,
    STATE_DELIVER_PENDING,
    STATE_QA_PENDING,
    STATE_TRIAGE_FIX_PENDING,
    STATE_SHIP_SIGNOFF_PENDING,
    STATE_DONE,
    STATE_HALTED,
)

STATE_SCHEMA_ID = "flow-state@1"
ORCHESTRATION_MODE_FLOW = "flow"

# Spawnable roles (flow-state.schema.json $defs/in_flight_op role enum). SHORT
# names — the internal registry keys are flow_plan/flow_plan_review/flow_deliver/
# flow_qa (effective_role_config normalizes; triage is the deliver role in triage
# mode). Read-only roles safe-respawn after a crash; mutating roles get the
# fingerprint reconciliation protocol (PLAN §4.2 Resume).
ROLE_PLAN = "plan"
ROLE_PLAN_REVIEW = "plan_review"
ROLE_DELIVER = "deliver"
ROLE_QA = "qa"
ROLE_TRIAGE = "triage"
READ_ONLY_ROLES: frozenset[str] = frozenset({ROLE_PLAN, ROLE_PLAN_REVIEW})
MUTATING_ROLES: frozenset[str] = frozenset({ROLE_DELIVER, ROLE_QA, ROLE_TRIAGE})
FLOW_SPAWN_ROLES: tuple[str, ...] = (
    ROLE_PLAN, ROLE_PLAN_REVIEW, ROLE_DELIVER, ROLE_QA, ROLE_TRIAGE)

# DecisionJournal phases (PLAN §4.4 three-phase crash-safe ingestion).
PHASE_VALIDATED = "validated"
PHASE_APPLIED = "applied"
PHASE_CONSUMED = "consumed"

# Effect-journal statuses (R3 P0-4).
EFFECT_INTENT = "intent"
EFFECT_DONE = "done"

#: Recorded as ``symbolic_ref`` when HEAD is detached; it NEVER equals a real
#: ref, so any fingerprint assertion against it fails (schema-documented).
DETACHED = "DETACHED"

#: flow_id / attempt ids share the driver's safe-id discipline (schema pattern).
SAFE_FLOW_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

_FINGERPRINT_COMPONENTS = (
    "head_oid", "symbolic_ref", "index_hash", "tracked_hash", "untracked_hash")


class FlowHardFail(Exception):
    """A deterministic flow gate failed — fail-closed, never a permissive
    default (mirror of driver.GateHardFail, which flow must not import).
    Carries the triggering ``reason``, the offending ``state``, and (when a
    checkpoint was written before raising) the checkpoint id + file path."""

    def __init__(self, reason: str, *, state: str = "",
                 checkpoint_id: str = "", checkpoint_path: str = ""):
        self.reason = reason
        self.state = state
        self.checkpoint_id = checkpoint_id
        self.checkpoint_path = checkpoint_path
        super().__init__(reason)


# --------------------------------------------------------------------------- #
# Workspace fingerprint (PLAN §4.2 R3 P0-2 / R2 P0-2).
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class WorkspaceFingerprint:
    head_oid: str
    symbolic_ref: str
    index_hash: str
    tracked_hash: str
    untracked_hash: str

    def to_dict(self) -> dict:
        return {c: getattr(self, c) for c in _FINGERPRINT_COMPONENTS}

    @classmethod
    def from_dict(cls, d: dict) -> "WorkspaceFingerprint":
        return cls(**{c: str(d[c]) for c in _FINGERPRINT_COMPONENTS})

    def diff(self, other: "WorkspaceFingerprint") -> list[str]:
        """Names of the components that differ (empty ⇒ identical). ANY non-empty
        diff fails a mutating-role resume assertion (PLAN §4.2 Resume)."""
        return [c for c in _FINGERPRINT_COMPONENTS
                if getattr(self, c) != getattr(other, c)]


def _git_out(repo_dir: str, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", repo_dir, *args],
        capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise FlowHardFail(
            f"git {' '.join(args)} failed in {repo_dir!r}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _path_content_sha(repo_dir: str, rel_path: str) -> str:
    """Deterministic content hash for one working-tree path. Symlinks hash their
    TARGET STRING (never followed), gitlink/submodule dirs hash a marker, and a
    deleted path hashes an absence marker — so delete vs edit vs retarget all
    move the component hash."""
    full = os.path.join(repo_dir, rel_path)
    h = hashlib.sha256()
    if os.path.islink(full):
        h.update(b"symlink\x00" + os.readlink(full).encode("utf-8", "replace"))
    elif os.path.isdir(full):
        h.update(b"gitlink\x00")
    elif os.path.isfile(full):
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    else:
        h.update(b"absent\x00")
    return h.hexdigest()


def _hash_entries(entries: list[str]) -> str:
    h = hashlib.sha256()
    for e in sorted(entries):
        h.update(e.encode("utf-8", "replace") + b"\x00")
    return h.hexdigest()


def worktree_status(repo_dir: str) -> list[tuple[str, str]]:
    """The SINGLE notion of "dirty" shared by the fingerprint and the deliver
    entry gates (verification P2-3): working-tree delta as ``(XY, path)``
    pairs — porcelain v1 ``-z``, untracked enumerated as files, rename
    heuristic off. ``.gitignore``d paths are not enumerated (same honest
    blind spot as the quickfix guard)."""
    raw = _git_out(repo_dir, ["status", "--porcelain=v1", "-z",
                              "--untracked-files=all", "--no-renames"])
    out: list[tuple[str, str]] = []
    for tok in raw.split("\x00"):
        if tok:
            out.append((tok[:2], tok[3:]))
    return out


def workspace_fingerprint(repo_dir: str, *,
                          allow_detached: bool = False) -> WorkspaceFingerprint:
    """Compute the unified workspace fingerprint (PLAN §4.2).

    ``symbolic_ref`` MUST resolve: a detached HEAD raises (fail-closed) unless
    ``allow_detached`` — the reconciliation path records the literal
    ``DETACHED``, which never satisfies a fingerprint comparison, so detach is
    still rejected at every assertion site.

    Determinism: ``--no-renames`` keeps the porcelain v1 stream free of the
    similarity heuristic (a rename enumerates as delete + add, both hashed);
    ``--untracked-files=all`` enumerates files, not directories.
    """
    head_oid = _git_out(repo_dir, ["rev-parse", "HEAD"]).strip()
    proc = subprocess.run(
        ["git", "-C", repo_dir, "symbolic-ref", "-q", "HEAD"],
        capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        if not allow_detached:
            raise FlowHardFail(
                f"detached HEAD in {repo_dir!r} — flow baselines/fingerprints "
                f"require a resolvable symbolic ref (R3 P0-2)")
        symbolic_ref = DETACHED
    else:
        symbolic_ref = proc.stdout.strip()

    index_hash = hashlib.sha256(
        _git_out(repo_dir, ["ls-files", "--stage", "-z"])
        .encode("utf-8", "replace")).hexdigest()

    tracked: list[str] = []
    untracked: list[str] = []
    for status, path in worktree_status(repo_dir):
        if status == "??":
            untracked.append(f"{path}\x00{_path_content_sha(repo_dir, path)}")
        else:
            tracked.append(
                f"{path}\x00{status}\x00{_path_content_sha(repo_dir, path)}")
    return WorkspaceFingerprint(
        head_oid=head_oid,
        symbolic_ref=symbolic_ref,
        index_hash=index_hash,
        tracked_hash=_hash_entries(tracked),
        untracked_hash=_hash_entries(untracked),
    )


# --------------------------------------------------------------------------- #
# InFlightOp (PLAN §4.2 Resume — crash safety for spawns).
# --------------------------------------------------------------------------- #
@dataclass
class InFlightOp:
    attempt_id: str
    role: str
    pre_spawn_fingerprint: WorkspaceFingerprint
    started_at: str

    def to_dict(self) -> dict:
        return {
            "attempt_id": self.attempt_id,
            "role": self.role,
            "pre_spawn_fingerprint": self.pre_spawn_fingerprint.to_dict(),
            "started_at": self.started_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "InFlightOp":
        return cls(
            attempt_id=str(d["attempt_id"]),
            role=str(d["role"]),
            pre_spawn_fingerprint=WorkspaceFingerprint.from_dict(
                d["pre_spawn_fingerprint"]),
            started_at=str(d["started_at"]),
        )


# --------------------------------------------------------------------------- #
# Effect journal (R3 P0-4) + DecisionJournal (R2 P0-5).
# --------------------------------------------------------------------------- #
@dataclass
class EffectJournalEntry:
    idempotency_key: str
    action_kind: str
    payload: dict
    pre_fingerprint: WorkspaceFingerprint
    status: str = EFFECT_INTENT
    post_fingerprint: Optional[WorkspaceFingerprint] = None

    def to_dict(self) -> dict:
        return {
            "idempotency_key": self.idempotency_key,
            "action_kind": self.action_kind,
            "payload": self.payload,
            "pre_fingerprint": self.pre_fingerprint.to_dict(),
            "status": self.status,
            # `done` REQUIRES the verified post fingerprint (schema-discriminated);
            # an `intent` entry omits it (conditional emit; null also validates).
            **({"post_fingerprint": self.post_fingerprint.to_dict()}
               if self.post_fingerprint is not None else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EffectJournalEntry":
        post = d.get("post_fingerprint")
        return cls(
            idempotency_key=str(d["idempotency_key"]),
            action_kind=str(d["action_kind"]),
            payload=dict(d["payload"]),
            pre_fingerprint=WorkspaceFingerprint.from_dict(d["pre_fingerprint"]),
            status=str(d["status"]),
            post_fingerprint=(WorkspaceFingerprint.from_dict(post)
                              if post is not None else None),
        )


@dataclass
class DecisionJournalEntry:
    decision_digest: str
    checkpoint_id: str
    checkpoint_digest: str
    phase: str
    decision: dict
    effect_journal: list[EffectJournalEntry] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "decision_digest": self.decision_digest,
            "checkpoint_id": self.checkpoint_id,
            "checkpoint_digest": self.checkpoint_digest,
            "phase": self.phase,
            "decision": self.decision,
            **({"effect_journal": [e.to_dict() for e in self.effect_journal]}
               if self.effect_journal else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DecisionJournalEntry":
        return cls(
            decision_digest=str(d["decision_digest"]),
            checkpoint_id=str(d["checkpoint_id"]),
            checkpoint_digest=str(d["checkpoint_digest"]),
            phase=str(d["phase"]),
            decision=dict(d["decision"]),
            effect_journal=[EffectJournalEntry.from_dict(e)
                            for e in d.get("effect_journal", [])],
        )


# --------------------------------------------------------------------------- #
# FlowState.
# --------------------------------------------------------------------------- #
@dataclass
class FlowState:
    flow_id: str
    requirement_snapshot: dict  # {"path": <run-dir-relative>, "sha256": <hex>}
    charter_hash: str
    state: str = STATE_IDLE
    plan_round: int = 0
    qa_round: int = 0
    spawn_count: int = 0
    eval_retry_used: bool = False
    plan_doc: Optional[dict] = None
    #: Cluster B — skill self-selection record {"requested","accepted","rejected"}
    #: (cumulative across plan rounds; rejected entries carry {"id","reason"}).
    skill_grant: Optional[dict] = None
    #: Cluster B — plan↔plan-review loop bookkeeping: the dry-stop accumulator,
    #: the nonconvergence armed window (baseline round + round budget, reset by
    #: rearm/re_scope), one-shot re_scope guidance, and the latest plan-review
    #: verdict transcript ref projected into the next plan revision.
    plan_loop: Optional[dict] = None
    #: Cluster D — QA↔triage loop bookkeeping: the dry-stop accumulator, human
    #: round grants (+ justification), the round-scoped triage eval-retry
    #: latch, the last consumed QA verdict ref (triage prompt authority), and
    #: the quarantined-verdict ref while a qa_allowlist_violation pause is open.
    qa_loop: Optional[dict] = None
    pre_deliver_baseline: Optional[WorkspaceFingerprint] = None
    qa_round_baseline: Optional[WorkspaceFingerprint] = None
    signoff_ref: Optional[str] = None
    in_flight_op: Optional[InFlightOp] = None
    decision_journal: list[DecisionJournalEntry] = field(default_factory=list)
    #: Cluster C — ENGINE-initiated external effects outside any human decision
    #: (the deliver-entry PLAN audit commit, R3 P0-5): same intent→done
    #: discipline + crash reconciliation as decision effect journals.
    engine_effects: list[EffectJournalEntry] = field(default_factory=list)
    halt: Optional[dict] = None
    budget: Optional[dict] = None
    audit_chain_head: Optional[str] = None
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "schema": STATE_SCHEMA_ID,
            "flow_id": self.flow_id,
            "orchestration_mode": ORCHESTRATION_MODE_FLOW,
            "state": self.state,
            "plan_round": self.plan_round,
            "qa_round": self.qa_round,
            "spawn_count": self.spawn_count,
            "requirement_snapshot": dict(self.requirement_snapshot),
            "charter_hash": self.charter_hash,
            "decision_journal": [e.to_dict() for e in self.decision_journal],
            "updated_at": self.updated_at,
            # Conditional-emit optionals (schema additionalProperties:false;
            # absent keys round-trip via from_dict defaults — RunState idiom).
            **({"eval_retry_used": True} if self.eval_retry_used else {}),
            **({"plan_doc": dict(self.plan_doc)}
               if self.plan_doc is not None else {}),
            **({"skill_grant": dict(self.skill_grant)}
               if self.skill_grant is not None else {}),
            **({"plan_loop": dict(self.plan_loop)}
               if self.plan_loop is not None else {}),
            **({"qa_loop": dict(self.qa_loop)}
               if self.qa_loop is not None else {}),
            **({"pre_deliver_baseline": self.pre_deliver_baseline.to_dict()}
               if self.pre_deliver_baseline is not None else {}),
            **({"qa_round_baseline": self.qa_round_baseline.to_dict()}
               if self.qa_round_baseline is not None else {}),
            **({"signoff_ref": self.signoff_ref}
               if self.signoff_ref is not None else {}),
            **({"in_flight_op": self.in_flight_op.to_dict()}
               if self.in_flight_op is not None else {}),
            **({"engine_effects": [e.to_dict() for e in self.engine_effects]}
               if self.engine_effects else {}),
            **({"halt": dict(self.halt)} if self.halt is not None else {}),
            **({"budget": dict(self.budget)} if self.budget is not None else {}),
            **({"audit_chain_head": self.audit_chain_head}
               if self.audit_chain_head is not None else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "FlowState":
        # BOTH-WAYS resume guard (PLAN §4.2): a non-flow state.json (the legacy
        # engine's RunState has neither key) must never load into the flow
        # engine, exactly as run_loop._reject_flow_charter blocks the reverse.
        if d.get("schema") != STATE_SCHEMA_ID:
            raise FlowHardFail(
                f"state.json is not a flow state (schema={d.get('schema')!r}; "
                f"expected {STATE_SCHEMA_ID!r}) — refusing resume (both-ways guard)")
        if d.get("orchestration_mode") != ORCHESTRATION_MODE_FLOW:
            raise FlowHardFail(
                f"state.json orchestration_mode={d.get('orchestration_mode')!r} "
                f"≠ 'flow' — refusing resume (both-ways guard)")
        ifo = d.get("in_flight_op")
        pre = d.get("pre_deliver_baseline")
        qab = d.get("qa_round_baseline")
        return cls(
            flow_id=str(d["flow_id"]),
            requirement_snapshot=dict(d["requirement_snapshot"]),
            charter_hash=str(d["charter_hash"]),
            state=str(d.get("state", STATE_IDLE)),
            plan_round=int(d.get("plan_round", 0)),
            qa_round=int(d.get("qa_round", 0)),
            spawn_count=int(d.get("spawn_count", 0)),
            eval_retry_used=bool(d.get("eval_retry_used", False)),
            plan_doc=dict(d["plan_doc"]) if d.get("plan_doc") is not None else None,
            skill_grant=(dict(d["skill_grant"])
                         if d.get("skill_grant") is not None else None),
            plan_loop=(dict(d["plan_loop"])
                       if d.get("plan_loop") is not None else None),
            qa_loop=(dict(d["qa_loop"])
                     if d.get("qa_loop") is not None else None),
            pre_deliver_baseline=(WorkspaceFingerprint.from_dict(pre)
                                  if pre is not None else None),
            qa_round_baseline=(WorkspaceFingerprint.from_dict(qab)
                               if qab is not None else None),
            signoff_ref=d.get("signoff_ref"),
            in_flight_op=InFlightOp.from_dict(ifo) if ifo is not None else None,
            decision_journal=[DecisionJournalEntry.from_dict(e)
                              for e in d.get("decision_journal", [])],
            engine_effects=[EffectJournalEntry.from_dict(e)
                            for e in d.get("engine_effects", [])],
            halt=dict(d["halt"]) if d.get("halt") is not None else None,
            budget=dict(d["budget"]) if d.get("budget") is not None else None,
            audit_chain_head=d.get("audit_chain_head"),
            updated_at=str(d.get("updated_at", "")),
        )


def save_state(state: FlowState, path: str, *, now: str) -> None:
    """Atomic persist (tmp + os.replace in the destination dir — same-filesystem
    rename, so a crash leaves either the old or the new state, never a torn
    file). Stamps ``updated_at`` from the caller-injected clock value."""
    state.updated_at = now
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(path) or ".", prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state.to_dict(), fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_state(path: str) -> FlowState:
    """Load a persisted flow state — REFUSES a missing file (a resume against an
    empty run home is an operator error, never a silent fresh start)."""
    if not os.path.isfile(path):
        raise FlowHardFail(f"state.json not found at {path!r} — cannot resume")
    with open(path, "r", encoding="utf-8") as fh:
        return FlowState.from_dict(json.load(fh))
