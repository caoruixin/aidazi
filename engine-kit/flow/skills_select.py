#!/usr/bin/env python3
"""flow.skills_select — plan-agent skill self-selection (flow-orchestration
PLAN §4.4 Skill 自选, fail-closed + role compatibility).

The plan verdict's ``requested_skills`` is validated against the CLOSED catalog
(``skills/registry.yaml`` — vendored + authored sections), capped at
``MAX_PLAN_REQUESTED_SKILLS`` (= 4, mirroring
``effective_role_config.MAX_SIGNAL_SELECTED_SKILLS``), and checked for ROLE
COMPATIBILITY. Accepted grants mount via a DEEP-COPIED charter overlay
(``tooling.<key>.skills = {"mode": "extend", "items": [{"id": sid,
"optional": true}]}``) resolved through ``effective_role_config
.resolve_role_config`` — the grant applies to later plan revisions +
deliver/triage, NEVER to qa or plan_review (judge independence). Rejected ids
(unknown / incompatible / disabled-by-charter / over cap) are recorded in
``state.skill_grant`` + audited + surfaced in the next plan prompt footer —
never silently dropped.

ROLE-COMPATIBILITY MECHANISM (decided per the R3 P1-3 latitude, documented
here): the catalog entries carry NO flow-role metadata today, and
``skills/registry.yaml`` + ``skill-catalog.schema.json`` are legacy-SHARED
surfaces (vendor-once, customize-freely model) — growing them a flow-only
``flow_roles`` field for three entries would widen a shared schema for no
generality. The role bar being enforced is a FLOW-GOVERNANCE invariant
(role-skill-model §4: judge/gate skills must not mount on author roles), so its
enforcement home is the flow engine: ``AUTHOR_MOUNT_DENYLIST`` below names the
judgment/gate skills barred from plan/deliver/triage mounting, each with its
rationale, FAIL-CLOSED (a denied id is rejected + recorded). Revisit at G2 when
``governance/flow-governance.md`` canonicalizes the invariant — if the catalog
ever grows real role metadata, that metadata supersedes this map.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
from typing import Any, Optional, Sequence

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

import effective_role_config as effective_roles  # noqa: E402

try:
    from .state import FlowHardFail  # noqa: E402
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from state import FlowHardFail  # noqa: E402

#: Cap on plan-requested skills (PLAN §4.4) — mirrors
#: effective_role_config.MAX_SIGNAL_SELECTED_SKILLS.
MAX_PLAN_REQUESTED_SKILLS = 4

#: Charter tooling keys a grant mounts to (triage rides the deliver key).
#: plan_review and qa are NEVER grant targets (independence).
GRANT_TARGET_CHARTER_KEYS: tuple[str, ...] = ("plan", "deliver")

#: The signoff-digest role map keys (flow-plan-signoff.schema.json): per-role
#: effective skill hashes frozen at signing. charter key → internal role name.
SIGNOFF_HASH_ROLES: tuple[tuple[str, str], ...] = (
    ("plan", "flow_plan"),
    ("deliver", "flow_deliver"),
    ("qa", "flow_qa"),
)

#: Judgment/gate skills BARRED from author-role (plan/deliver/triage) mounting
#: — fail-closed, with written rationale (role-skill-model §4: cross-role gate
#: skills poison the author/judge separation the flow chain depends on).
AUTHOR_MOUNT_DENYLIST: dict[str, str] = {
    "code-review-excellence": (
        "review-gate skill (code_reviewer default) — judge/gate skills are "
        "barred from author roles (role-skill-model §4)"),
    "advanced-evaluation": (
        "acceptance/QA judge skill (also §3.6 calibration-coupled) — barred "
        "from author roles (role-skill-model §4)"),
    "anti-hardcode-review-kernel": (
        "review-gate kernel (authored reviewer exemplar) — barred from author "
        "roles (role-skill-model §4)"),
}


def load_catalog(framework_root: Optional[str] = None) -> dict:
    """The CLOSED skill catalog (fail-closed: unresolvable root/catalog raises)."""
    root = framework_root or effective_roles.find_framework_root()
    if not root:
        raise FlowHardFail(
            "framework root containing skills/registry.yaml not found — "
            "cannot validate requested skills (fail-closed)")
    try:
        return effective_roles.load_skill_catalog(root)
    except effective_roles.EffectiveConfigError as exc:
        raise FlowHardFail(f"skill catalog unreadable: {exc}")


def catalog_ids(catalog: dict) -> set[str]:
    ids: set[str] = set()
    for section in ("skills", "authored"):
        entries = catalog.get(section) or {}
        if isinstance(entries, dict):
            ids |= set(entries)
    return ids


def catalog_index(catalog: dict) -> list[tuple[str, str]]:
    """(id, one-line title) rows for the plan prompt, sorted by id."""
    out: list[tuple[str, str]] = []
    for section in ("skills", "authored"):
        entries = catalog.get(section) or {}
        if not isinstance(entries, dict):
            continue
        for sid in entries:
            entry = entries[sid] if isinstance(entries[sid], dict) else {}
            out.append((sid, str(entry.get("title") or sid)))
    return sorted(out, key=lambda t: t[0])


def _charter_disabled_targets(charter: Optional[dict]) -> list[str]:
    """Grant-target charter keys whose charter skills mode is 'disable' — a
    grant cannot mount there, so requests are rejected (never half-mounted)."""
    if not isinstance(charter, dict):
        return []
    tooling = charter.get("tooling") or {}
    disabled: list[str] = []
    for key in GRANT_TARGET_CHARTER_KEYS:
        raw = (tooling.get(key) or {}).get("skills")
        if isinstance(raw, dict) and raw.get("mode") == "disable":
            disabled.append(key)
    return disabled


def validate_requested_skills(
        requested: Any, catalog: dict, *,
        charter: Optional[dict] = None,
        already_accepted: Sequence[str] = ()) -> tuple[list[str], list[dict]]:
    """Validate one plan verdict's ``requested_skills``.

    Returns ``(accepted, rejected)`` — ``rejected`` entries are
    ``{"id", "reason"}``. FAIL-CLOSED: anything not exactly a known,
    role-compatible catalog id inside the cap is rejected (and a non-list
    request shape rejects everything).

    The cap is CUMULATIVE ACROSS ROUNDS (Cluster-B verification P1): pass the
    flow's existing ``state.skill_grant["accepted"]`` as ``already_accepted``
    — prior grants count toward ``MAX_PLAN_REQUESTED_SKILLS``, so successive
    rounds cannot ratchet past the cap 4-then-1-then-1. Re-requesting an
    ALREADY-granted id is idempotent, never an overflow."""
    if requested is None:
        return [], []
    if not isinstance(requested, (list, tuple)):
        return [], [{"id": repr(requested),
                     "reason": "requested_skills must be an array of skill ids"}]
    known = catalog_ids(catalog)
    disabled = _charter_disabled_targets(charter)
    granted: set[str] = {str(s) for s in already_accepted}
    accepted: list[str] = []
    rejected: list[dict] = []
    seen: set[str] = set()
    newly_accepted = 0
    for raw in requested:
        sid = str(raw).strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        if disabled:
            rejected.append({
                "id": sid,
                "reason": (f"charter disables skill mounting for grant target "
                           f"role(s) {disabled} (skills mode 'disable') — no "
                           f"grant can mount")})
            continue
        if sid not in known:
            rejected.append({"id": sid,
                             "reason": "not in the closed skill catalog "
                                       "(skills/registry.yaml)"})
            continue
        if sid in AUTHOR_MOUNT_DENYLIST:
            rejected.append({"id": sid,
                             "reason": AUTHOR_MOUNT_DENYLIST[sid]})
            continue
        if sid in granted:
            accepted.append(sid)  # idempotent re-request of an existing grant
            continue
        if len(granted) + newly_accepted >= MAX_PLAN_REQUESTED_SKILLS:
            rejected.append({
                "id": sid,
                "reason": (f"over the requested-skills cap "
                           f"({MAX_PLAN_REQUESTED_SKILLS}) — cumulative "
                           f"across rounds ({len(granted)} already granted)")})
            continue
        accepted.append(sid)
        newly_accepted += 1
    return accepted, rejected


def build_overlay_charter(charter: dict, accepted: Sequence[str]) -> dict:
    """A DEEP COPY of the charter with the accepted grants mounted as
    optional-extend skill bindings on the grant-target keys (plan + deliver;
    triage rides deliver). The signed charter object is NEVER mutated."""
    overlay = copy.deepcopy(charter)
    if not accepted:
        return overlay
    items = [{"id": sid, "optional": True} for sid in accepted]
    tooling = overlay.setdefault("tooling", {})
    for key in GRANT_TARGET_CHARTER_KEYS:
        rc = tooling.setdefault(key, {})
        raw = rc.get("skills")
        if raw is None:
            rc["skills"] = {"mode": "extend", "items": list(items)}
        elif isinstance(raw, dict):
            if raw.get("mode") == "disable":
                # validate_requested_skills rejects grants for disabled
                # targets; reaching here means a stale grant vs a charter that
                # cannot mount it — refuse loudly rather than half-mount.
                raise FlowHardFail(
                    f"skill grant cannot mount: charter tooling.{key}.skills "
                    f"mode is 'disable' (fail-closed)")
            raw.setdefault("items", [])
            existing = {effective_roles._binding_id(e)  # noqa: SLF001
                        for e in raw["items"]}
            raw["items"] = list(raw["items"]) + [
                i for i in items if i["id"] not in existing]
        elif isinstance(raw, list):
            # Legacy explicit array == replace-mode bindings; keep them and
            # append the grants in the normalized {mode, items} shape.
            existing = {effective_roles._binding_id(e) for e in raw}  # noqa: SLF001
            rc["skills"] = {"mode": "replace",
                            "items": list(raw) + [i for i in items
                                                  if i["id"] not in existing]}
        else:
            raise FlowHardFail(
                f"charter tooling.{key}.skills has an unrecognized shape "
                f"({type(raw).__name__}) — refusing to overlay (fail-closed)")
    return overlay


def effective_skill_hash_by_role(
        charter: dict, accepted: Sequence[str] = (), *,
        framework_root: Optional[str] = None,
        catalog: Optional[dict] = None) -> dict[str, str]:
    """Per-role effective skill-set hashes for the signoff digest (PLAN §4.4):
    resolve each signed role's effective config against the GRANT OVERLAY
    (plan/deliver mount grants; qa resolves against the pristine charter — the
    overlay never touches its key) and take ``skill_set_hash``."""
    overlaid = build_overlay_charter(charter, accepted)
    out: dict[str, str] = {}
    for charter_key, role_name in SIGNOFF_HASH_ROLES:
        try:
            cfg = effective_roles.resolve_role_config(
                overlaid, charter_key,
                framework_root=framework_root, catalog=catalog)
        except effective_roles.EffectiveConfigError as exc:
            raise FlowHardFail(
                f"effective skill config for role {role_name!r} failed: {exc}")
        out[role_name] = cfg.skill_set_hash
    return out


def skill_grant_digest(grant: Optional[dict]) -> str:
    """Deterministic digest of a state.skill_grant record (audit convenience)."""
    return hashlib.sha256(json.dumps(
        grant or {}, sort_keys=True, separators=(",", ":")).encode(
            "utf-8")).hexdigest()


__all__ = [
    "MAX_PLAN_REQUESTED_SKILLS",
    "GRANT_TARGET_CHARTER_KEYS",
    "AUTHOR_MOUNT_DENYLIST",
    "SIGNOFF_HASH_ROLES",
    "load_catalog",
    "catalog_ids",
    "catalog_index",
    "validate_requested_skills",
    "build_overlay_charter",
    "effective_skill_hash_by_role",
    "skill_grant_digest",
]
