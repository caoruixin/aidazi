#!/usr/bin/env python3
"""flow.signoff — plan signoff: scope hash, stamp, delta chain, freshness
(flow-orchestration PLAN §4.4 签署与 freshness; flow-plan-signoff.schema.json).

The campaign signoff IDIOM (campaign.py compute_signed_scope_hash :4772 /
stamp :4853 / status :5062) is COPIED milestone-free — campaign.py is never
imported (PLAN §2 decision 1).

- base ``signed_scope_hash = sha256(canonical_json({flow_id, plan_doc_sha256,
  requirement_snapshot_sha256, charter_hash, effective_skill_hash_by_role}))``
  with PER-ROLE effective skill hashes (a post-sign skill change for ANY signed
  role goes stale).
- Human-authorized post-sign authority changes form the ORDERED DELTA CHAIN
  (R2 P0-4): each delta binds the previous digest; the EFFECTIVE signoff digest
  is the chain head; delta content is the COMPLETE post-change authority and
  enters the freshness basis (a ``skill_grant`` delta REPLACES the base
  per-role hash map as the live-compare authority).
- ``plan_signoff_status`` recomputes ALL inputs live on every call —
  signed / stale / unsigned; ``freshness_check`` is wired into
  ``engine.set_signoff_freshness_check`` and fires a ``plan_signoff``
  checkpoint + raises FlowHardFail on any drift (the resume path after
  ``--sign-plan`` IS the freshness gate).

RE-SIGN semantics (after stale): ``sign_plan`` writes a FRESH signoff document
over the live inputs with an EMPTY delta chain — prior deltas are NOT carried
forward (the new base already covers the live authority the human is looking
at). Anything bound to the old chain head (e.g. a previously authored ship
decision) no longer matches — by design.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from typing import Any, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
_AUDIT_DIR = os.path.join(_ENGINE_KIT_DIR, "audit")
for _p in (_ENGINE_KIT_DIR, _AUDIT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log as audit  # noqa: E402

try:
    from .engine import load_flow_schemas, validate_against  # noqa: E402
    from .ledger import LEDGER_FILENAME, PHASE_PLAN_REVIEW, RoundLedger  # noqa: E402
    from .state import (  # noqa: E402
        STATE_HALTED, STATE_PLAN_SIGNOFF_PENDING, FlowHardFail)
    from . import skills_select  # noqa: E402
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from engine import load_flow_schemas, validate_against  # noqa: E402
    from ledger import LEDGER_FILENAME, PHASE_PLAN_REVIEW, RoundLedger  # noqa: E402
    from state import (  # noqa: E402
        STATE_HALTED, STATE_PLAN_SIGNOFF_PENDING, FlowHardFail)
    import skills_select  # noqa: E402

SIGNOFF_SCHEMA_ID = "flow-plan-signoff@1"
SIGNOFF_FILENAME = "signoff.json"
CHECKPOINT_PLAN_SIGNOFF = "plan_signoff"

STATUS_SIGNED = "signed"
STATUS_STALE = "stale"
STATUS_UNSIGNED = "unsigned"

_BASE_FIELDS = ("plan_doc_sha256", "requirement_snapshot_sha256",
                "charter_hash", "effective_skill_hash_by_role")


# --------------------------------------------------------------------------- #
# Pure digest helpers.
# --------------------------------------------------------------------------- #
def compute_signed_scope_hash(flow_id: str, base: dict) -> str:
    """PLAN §4.4: sha256 over canonical_json({flow_id} ∪ base)."""
    basis = {"flow_id": flow_id}
    for key in _BASE_FIELDS:
        basis[key] = base[key]
    return hashlib.sha256(
        audit.canonical_json(basis).encode("utf-8")).hexdigest()


def delta_digest(prev_digest: str, kind: str, content: dict) -> str:
    """flow-plan-signoff delta digest: sha256(canonical_json({prev_digest,
    kind, content})) — each delta BINDS the previous chain element."""
    return hashlib.sha256(audit.canonical_json(
        {"prev_digest": prev_digest, "kind": kind,
         "content": content}).encode("utf-8")).hexdigest()


def effective_digest(doc: dict) -> str:
    """The AUTHORITY CHAIN HEAD: the last delta's digest, else the base hash."""
    deltas = doc.get("deltas") or []
    if deltas:
        return str(deltas[-1]["digest"])
    return str(doc["signed_scope_hash"])


def verify_chain(doc: dict) -> Optional[str]:
    """None iff the signoff document's digests are internally consistent;
    else a one-line problem description (base recompute + every delta link)."""
    recomputed = compute_signed_scope_hash(str(doc.get("flow_id", "")),
                                           doc.get("base") or {})
    if recomputed != doc.get("signed_scope_hash"):
        return ("signed_scope_hash does not match the recomputed base digest "
                "(tampered or mis-authored signoff)")
    head = str(doc["signed_scope_hash"])
    for i, delta in enumerate(doc.get("deltas") or []):
        if delta.get("prev_digest") != head:
            return (f"delta[{i}].prev_digest does not bind the prior chain "
                    f"element (chain broken)")
        expect = delta_digest(head, str(delta.get("kind")),
                              dict(delta.get("content") or {}))
        if delta.get("digest") != expect:
            return f"delta[{i}].digest does not match its content (tampered)"
        head = str(delta["digest"])
    return None


def chain_authority(doc: dict) -> dict:
    """The CURRENT authority for the live-recompute comparison: the base,
    overridden per-kind by the LATEST delta of that kind (delta content is the
    complete post-change authority — R2 P0-4)."""
    authority = {k: doc["base"][k] for k in _BASE_FIELDS}
    for delta in doc.get("deltas") or []:
        if delta.get("kind") == "skill_grant":
            authority["effective_skill_hash_by_role"] = dict(
                delta["content"]["effective_skill_hash_by_role"])
    return authority


# --------------------------------------------------------------------------- #
# Engine-attached document I/O.
# --------------------------------------------------------------------------- #
def _signoff_schema(engine: Any) -> dict:
    schema = (engine.schemas or {}).get("plan_signoff")
    if schema is None:  # custom-injected schema table without the key
        schema = load_flow_schemas()["plan_signoff"]
    return schema


def signoff_path(engine: Any) -> str:
    return os.path.join(engine.run_dir, SIGNOFF_FILENAME)


def load_signoff(engine: Any) -> dict:
    """Load + schema-validate the signoff document (fail-closed)."""
    path = signoff_path(engine)
    if not os.path.isfile(path):
        raise FlowHardFail(f"plan signoff document not found at {path!r}")
    with open(path, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    err = validate_against(doc, _signoff_schema(engine))
    if err is not None:
        raise FlowHardFail(
            f"signoff document violates flow-plan-signoff.schema.json: {err}")
    return doc


def _write_signoff(engine: Any, doc: dict) -> str:
    err = validate_against(doc, _signoff_schema(engine))
    if err is not None:
        raise FlowHardFail(
            f"refusing to write a signoff that violates "
            f"flow-plan-signoff.schema.json: {err}")
    path = signoff_path(engine)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                               prefix=".signoff-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


# --------------------------------------------------------------------------- #
# Live input recomputation.
# --------------------------------------------------------------------------- #
def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _accepted_grants(engine: Any) -> list[str]:
    grant = (engine.state.skill_grant or {}) if engine.state else {}
    return [str(s) for s in (grant.get("accepted") or [])]


def live_inputs(engine: Any) -> tuple[dict, list[str]]:
    """Recompute every signoff base input LIVE. Returns (inputs, problems) —
    an input that cannot be recomputed is reported as a problem (and freshness
    can then never certify: fail-closed)."""
    st = engine.state
    inputs: dict = {}
    problems: list[str] = []

    plan_doc = st.plan_doc or {}
    plan_rel = plan_doc.get("path")
    if not plan_rel:
        problems.append("no PLAN document recorded in state")
    else:
        plan_abs = os.path.join(engine.repo_dir, plan_rel)
        if not os.path.isfile(plan_abs):
            problems.append(f"PLAN document missing at {plan_rel!r}")
        else:
            inputs["plan_doc_sha256"] = _sha256_file(plan_abs)

    snap = st.requirement_snapshot or {}
    snap_abs = os.path.join(engine.run_dir, snap.get("path", ""))
    if not os.path.isfile(snap_abs):
        problems.append("requirement snapshot missing from the run home")
    else:
        inputs["requirement_snapshot_sha256"] = _sha256_file(snap_abs)

    inputs["charter_hash"] = engine.charter_hash

    try:
        inputs["effective_skill_hash_by_role"] = (
            skills_select.effective_skill_hash_by_role(
                engine.charter, _accepted_grants(engine)))
    except FlowHardFail as exc:
        problems.append(f"per-role effective skill hashes not recomputable: "
                        f"{exc.reason}")
    return inputs, problems


def plan_signoff_status(engine: Any) -> tuple[str, list[str]]:
    """signed / stale / unsigned — recomputing ALL inputs live, every call
    (campaign :5062 idiom, milestone-free)."""
    st = engine.state
    if st is None:
        raise FlowHardFail("plan_signoff_status needs a loaded flow state")
    if not st.signoff_ref:
        return STATUS_UNSIGNED, ["no plan signoff on record"]
    try:
        doc = load_signoff(engine)
    except FlowHardFail as exc:
        return STATUS_STALE, [exc.reason]
    if doc.get("flow_id") != engine.flow_id:
        return STATUS_STALE, [
            f"signoff flow_id {doc.get('flow_id')!r} is not this flow"]
    chain_problem = verify_chain(doc)
    if chain_problem is not None:
        return STATUS_STALE, [chain_problem]
    authority = chain_authority(doc)
    inputs, problems = live_inputs(engine)
    reasons = list(problems)
    labels = {
        "plan_doc_sha256": "PLAN document content",
        "requirement_snapshot_sha256": "requirement snapshot content",
        "charter_hash": "charter content",
        "effective_skill_hash_by_role": "per-role effective skill config",
    }
    for key in _BASE_FIELDS:
        if key not in inputs:
            continue  # already reported as a problem above
        if inputs[key] != authority[key]:
            reasons.append(f"{labels[key]} drifted since signing ({key})")
    if reasons:
        return STATUS_STALE, reasons
    return STATUS_SIGNED, []


# --------------------------------------------------------------------------- #
# Stamp (--sign-plan) + delta append.
# --------------------------------------------------------------------------- #
def sign_plan(engine: Any, *, signer: str) -> tuple[str, str]:
    """Compute + stamp the plan signoff (CLI ``--sign-plan``). REFUSES (raises
    FlowHardFail) when the flow is not AT the plan-signoff gate — state
    ``plan_signoff_pending`` or halted at a ``plan_signoff`` checkpoint — or
    when plan review has not PASSed (engine-derived blocking count of the last
    review round must be 0). Returns ``(signed_scope_hash, path)``.

    Consuming the stamp: a halted-at-plan_signoff pause is CLOSED here (halt
    cleared, state restored to the pause's resume target) so the next
    ``--resume`` re-enters the gate and re-verifies freshness — the resume path
    IS the freshness gate (PLAN §4.2)."""
    if engine.state is None:
        engine._resume_preflight()
    st = engine.state
    if not signer or not str(signer).strip():
        raise FlowHardFail("--sign-plan requires a non-empty signer")
    halt = st.halt or {}
    at_gate = (st.state == STATE_PLAN_SIGNOFF_PENDING
               or (st.state == STATE_HALTED
                   and halt.get("checkpoint_id") == CHECKPOINT_PLAN_SIGNOFF))
    if not at_gate:
        raise FlowHardFail(
            f"--sign-plan refused: the flow is at state {st.state!r}"
            + (f" (checkpoint {halt.get('checkpoint_id')!r})" if halt else "")
            + " — plan signoff is only valid at the plan_signoff gate")
    ledger_file = os.path.join(engine.run_dir, LEDGER_FILENAME)
    if not os.path.isfile(ledger_file):
        raise FlowHardFail(
            "--sign-plan refused: no round ledger — plan review has not run")
    led = RoundLedger.load(ledger_file,
                           schema=(engine.schemas or {}).get("round_ledger"))
    reviews = led.rounds_for(PHASE_PLAN_REVIEW)
    if not reviews:
        raise FlowHardFail(
            "--sign-plan refused: no plan-review round recorded")
    # RECOMPUTE the blocking count from the folded findings themselves —
    # never trust the ledger file's stored derived_blocking_count field (a
    # hand-edited ledger must not be able to sign past open P0s;
    # verification P2-4).
    open_blocking = led.derived_blocking_count(PHASE_PLAN_REVIEW)
    if open_blocking != 0:
        raise FlowHardFail(
            f"--sign-plan refused: plan review has not PASSed — "
            f"{open_blocking} blocking finding(s) open after review round "
            f"{reviews[-1].round}")

    inputs, problems = live_inputs(engine)
    if problems:
        raise FlowHardFail(
            "--sign-plan refused: " + "; ".join(problems))
    # The plan being signed must be EXACTLY the reviewed plan: the engine-
    # recorded sha (set when the verdict was materialized) must match the live
    # file — an out-of-band PLAN.md edit is never blessed by a signature.
    recorded = (st.plan_doc or {}).get("sha256")
    if recorded != inputs["plan_doc_sha256"]:
        raise FlowHardFail(
            "--sign-plan refused: PLAN.md content differs from the reviewed "
            "version recorded in state (out-of-band edit; fail-closed)")
    snap_recorded = (st.requirement_snapshot or {}).get("sha256")
    if snap_recorded != inputs["requirement_snapshot_sha256"]:
        raise FlowHardFail(
            "--sign-plan refused: the requirement snapshot no longer matches "
            "its recorded sha256 (run-home tamper; fail-closed)")

    base = {k: inputs[k] for k in _BASE_FIELDS}
    signed_hash = compute_signed_scope_hash(engine.flow_id, base)
    prior_ref = st.signoff_ref
    doc = {
        "schema": SIGNOFF_SCHEMA_ID,
        "flow_id": engine.flow_id,
        "base": base,
        "signed_scope_hash": signed_hash,
        "signer": str(signer),
        "signed_at": engine.clock(),
        "deltas": [],
    }
    path = _write_signoff(engine, doc)
    st.signoff_ref = SIGNOFF_FILENAME
    resumed_from = None
    if st.state == STATE_HALTED and halt.get("checkpoint_id") == \
            CHECKPOINT_PLAN_SIGNOFF:
        resumed_from = halt.get("checkpoint_digest")
        st.halt = None
        st.state = halt.get("halt_resume_state") or STATE_PLAN_SIGNOFF_PENDING
    engine._audit("plan_signed", {
        "signed_scope_hash": signed_hash,
        "base": base,
        "signer": str(signer),
        "re_sign": bool(prior_ref),
        "closed_checkpoint_digest": resumed_from,
    })
    engine._save_state()
    return signed_hash, path


def append_delta(engine: Any, *, kind: str, content: dict,
                 signer: str) -> str:
    """Append one human-signed authority delta to the chain (allowlist
    extension / scope amendment / skill grant — Cluster D's decision appliers
    call this). Returns the NEW chain head digest. Anything bound to the old
    head (e.g. an already-authored ship decision) no longer matches."""
    doc = load_signoff(engine)
    prev = effective_digest(doc)
    digest = delta_digest(prev, kind, dict(content))
    doc.setdefault("deltas", []).append({
        "prev_digest": prev,
        "digest": digest,
        "kind": kind,
        "content": dict(content),
        "signer": str(signer),
        "signed_at": engine.clock(),
    })
    _write_signoff(engine, doc)
    engine._audit("signoff_delta_appended", {
        "kind": kind,
        "prev_digest": prev,
        "digest": digest,
        "signer": str(signer),
    })
    if engine.state is not None:
        engine._save_state()
    return digest


# --------------------------------------------------------------------------- #
# The engine freshness hook (set_signoff_freshness_check).
# --------------------------------------------------------------------------- #
def freshness_check(engine: Any) -> None:
    """Wired into ``engine.set_signoff_freshness_check`` — called by the
    chassis before every mutating (post-signoff) spawn, and by Cluster C/D
    before eval/terminal transitions. Anything but a fresh signature fires a
    ``plan_signoff`` checkpoint (stale/unsigned variant, resuming at the
    interrupted state) and raises FlowHardFail (fail-closed)."""
    status, reasons = plan_signoff_status(engine)
    if status == STATUS_SIGNED:
        return
    st = engine.state
    interrupted = st.state
    reason_md = "\n".join(f"- {r}" for r in reasons) or "- (no detail)"
    path, _digest = engine._fire_checkpoint(
        CHECKPOINT_PLAN_SIGNOFF,
        context_md=(
            f"Plan signoff is `{status}` — a post-signoff operation in state "
            f"`{interrupted}` was REFUSED (fail-closed).\n\n"
            f"Freshness recompute found:\n{reason_md}\n\n"
            f"Re-sign via `--sign-plan` after reviewing the drift, or abort."),
        options_md=("- re-sign: flow CLI `--sign-plan` (then `--resume`)\n"
                    "  (for PLAN-edit drift: first restore the REVIEWED plan "
                    "content — --sign-plan refuses to bless content that "
                    "differs from the state-recorded reviewed sha)\n"
                    "- abort (decision file, rationale required)"),
        resume_state=interrupted,
        reason=f"plan signoff {status} before a post-signoff operation")
    engine._audit("signoff_stale", {
        "status": status, "reasons": reasons, "state": interrupted,
        "checkpoint": os.path.relpath(path, engine.run_dir)})
    engine._save_state()
    raise FlowHardFail(
        f"plan signoff {status}: " + "; ".join(reasons),
        state=interrupted,
        checkpoint_id=CHECKPOINT_PLAN_SIGNOFF,
        checkpoint_path=path)


__all__ = [
    "SIGNOFF_SCHEMA_ID",
    "SIGNOFF_FILENAME",
    "CHECKPOINT_PLAN_SIGNOFF",
    "STATUS_SIGNED",
    "STATUS_STALE",
    "STATUS_UNSIGNED",
    "compute_signed_scope_hash",
    "delta_digest",
    "effective_digest",
    "verify_chain",
    "chain_authority",
    "signoff_path",
    "load_signoff",
    "live_inputs",
    "plan_signoff_status",
    "sign_plan",
    "append_delta",
    "freshness_check",
]
