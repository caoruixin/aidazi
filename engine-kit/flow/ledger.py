#!/usr/bin/env python3
"""flow.ledger — the engine-owned round + findings ledger (flow-orchestration
PLAN §4.1 ledger.py / §4.4 引擎侧派生计数).

``RoundLedger`` replaces what a human re-pastes 400-1100 prompt lines of every
round today (PLAN §1): per-loop rounds (plan_review now; the QA loop reuses the
same machinery in Cluster D) with the finding state machine
``open → fixed | rejected | contested | resolved``, ENGINE-DERIVED blocking
counts (severity ∈ {P0,P1} ∧ status open — the ONLY number loop decisions use;
the verdict's self-reported count is stored alongside for the mandatory
equality cross-check), the scope manifest + environment fixtures carried
between rounds, and ``render_for_prompt`` — the round-history projection
injected into revise/review prompts.

Ledger rounds are FOLDED SNAPSHOTS: each round entry records the full finding
state AFTER consuming that round's verdict (so any round is auditable on its
own and streak/dry-stop questions read straight off consecutive snapshots).

Finding identity: the verdict ``id`` is the stable key (the prompts carry the
finding-id stability contract). When a reviewer breaks id stability anyway, an
UNSEEN id that unambiguously matches exactly ONE not-re-raised OPEN finding by
the ``(severity, first-evidence-file, category)`` heuristic is folded as a
RE-RAISE of that finding: the new id becomes the key (later rounds will use
it) but inherits ``first_seen_round`` — so a renamed finding never counts as
"new" (dry-stop) and never resets a P0-streak. Ambiguous matches stay
conservative: the finding is treated as genuinely new. (The PLAN names the key
"severity + first-evidence-file"; ``category`` — schema-required on every
plan-review finding — is ADDED as a strictly-tightening component because
distinct findings routinely cite the same document at the same severity, and a
file-only key false-folds them, corrupting the dry-stop counter in the honest
convergence case. QA findings carry no category; the component is then empty
and the key degrades to the PLAN's two-part shape.)

Persistence: ``run_dir/round-ledger.json``, validated against
``schemas/flow/flow-round-ledger.schema.json`` FAIL-CLOSED both ways
(a ledger that does not validate is never written and never trusted).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
_AUDIT_DIR = os.path.join(_ENGINE_KIT_DIR, "audit")
for _p in (_ENGINE_KIT_DIR, _AUDIT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import audit_log as audit  # noqa: E402  (canonical_json)

try:
    from .state import FlowHardFail  # noqa: E402
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from state import FlowHardFail  # noqa: E402

LEDGER_SCHEMA_ID = "flow-round-ledger@1"
LEDGER_FILENAME = "round-ledger.json"

PHASE_PLAN_REVIEW = "plan_review"
PHASE_QA = "qa"

STATUS_OPEN = "open"
STATUS_FIXED = "fixed"
STATUS_REJECTED = "rejected"
STATUS_CONTESTED = "contested"
STATUS_RESOLVED = "resolved"
FINDING_STATUSES = (STATUS_OPEN, STATUS_FIXED, STATUS_REJECTED,
                    STATUS_CONTESTED, STATUS_RESOLVED)

BLOCKING_SEVERITIES = frozenset({"P0", "P1"})


def verdict_sha256(verdict: dict) -> str:
    """Deterministic content hash of a raw verdict (evidence binding)."""
    return hashlib.sha256(
        audit.canonical_json(verdict).encode("utf-8")).hexdigest()


def _first_evidence_file(finding: dict) -> str:
    ev = finding.get("evidence") or []
    if not ev:
        return ""
    head = str(ev[0])
    return head.rsplit(":", 1)[0] if ":" in head else head


@dataclass
class FindingRecord:
    id: str
    severity: str
    status: str
    first_seen_round: int
    rationale: str = ""
    commit_ref: str = ""
    #: first evidence file + reviewer category recorded when the finding was
    #: last reported — the id-stability fallback key components. PERSISTED
    #: (the fallback must survive a process restart between rounds).
    evidence_file: str = ""
    category: str = ""
    #: consecutive rounds this finding has ended OPEN (identity-continuous:
    #: an id-stability fold inherits it) — the P0-streak trigger reads it.
    open_streak: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "severity": self.severity,
            "status": self.status,
            "first_seen_round": self.first_seen_round,
            **({"rationale": self.rationale} if self.rationale else {}),
            **({"commit_ref": self.commit_ref} if self.commit_ref else {}),
            **({"evidence_file": self.evidence_file}
               if self.evidence_file else {}),
            **({"category": self.category} if self.category else {}),
            **({"open_streak": self.open_streak} if self.open_streak else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "FindingRecord":
        return cls(
            id=str(d["id"]),
            severity=str(d["severity"]),
            status=str(d["status"]),
            first_seen_round=int(d["first_seen_round"]),
            rationale=str(d.get("rationale", "")),
            commit_ref=str(d.get("commit_ref", "")),
            evidence_file=str(d.get("evidence_file", "")),
            category=str(d.get("category", "")),
            open_streak=int(d.get("open_streak", 0)),
        )

    @property
    def blocking(self) -> bool:
        return self.severity in BLOCKING_SEVERITIES and self.status == STATUS_OPEN


@dataclass
class RoundEntry:
    round: int
    phase: str
    findings: list[FindingRecord]
    derived_blocking_count: int
    reported_blocking_count: int
    verdict_sha256: str = ""

    def to_dict(self) -> dict:
        return {
            "round": self.round,
            "phase": self.phase,
            "findings": [f.to_dict() for f in self.findings],
            "derived_blocking_count": self.derived_blocking_count,
            "reported_blocking_count": self.reported_blocking_count,
            **({"verdict_sha256": self.verdict_sha256}
               if self.verdict_sha256 else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RoundEntry":
        return cls(
            round=int(d["round"]),
            phase=str(d["phase"]),
            findings=[FindingRecord.from_dict(f) for f in d.get("findings", [])],
            derived_blocking_count=int(d["derived_blocking_count"]),
            reported_blocking_count=int(d["reported_blocking_count"]),
            verdict_sha256=str(d.get("verdict_sha256", "")),
        )


class RoundLedger:
    """Per-flow round + findings ledger (plan_review + qa phases share it;
    per-phase views everywhere)."""

    def __init__(self, flow_id: str):
        self.flow_id = flow_id
        self.rounds: list[RoundEntry] = []
        self.scope_manifest: dict = {}
        self.env_fixtures: list[dict] = []

    # ------------------------------------------------------------------ #
    # Serialization + persistence (schema fail-closed both ways).
    # ------------------------------------------------------------------ #
    def to_dict(self) -> dict:
        return {
            "schema": LEDGER_SCHEMA_ID,
            "flow_id": self.flow_id,
            "rounds": [r.to_dict() for r in self.rounds],
            **({"scope_manifest": dict(self.scope_manifest)}
               if self.scope_manifest else {}),
            **({"env_fixtures": [dict(e) for e in self.env_fixtures]}
               if self.env_fixtures else {}),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RoundLedger":
        if d.get("schema") != LEDGER_SCHEMA_ID:
            raise FlowHardFail(
                f"round ledger schema {d.get('schema')!r} != {LEDGER_SCHEMA_ID!r}")
        led = cls(flow_id=str(d["flow_id"]))
        led.rounds = [RoundEntry.from_dict(r) for r in d.get("rounds", [])]
        led.scope_manifest = dict(d.get("scope_manifest") or {})
        led.env_fixtures = [dict(e) for e in d.get("env_fixtures", [])]
        return led

    def digest(self) -> str:
        """sha256 over the canonical ledger document (the ship binding input)."""
        return hashlib.sha256(
            audit.canonical_json(self.to_dict()).encode("utf-8")).hexdigest()

    @staticmethod
    def _validate(doc: dict, schema: Optional[dict]) -> None:
        if schema is None:
            return
        try:
            from .engine import validate_against  # noqa: E402
        except ImportError:  # pragma: no cover - script execution
            from engine import validate_against  # noqa: E402
        err = validate_against(doc, schema)
        if err is not None:
            raise FlowHardFail(
                f"round ledger violates flow-round-ledger.schema.json: {err}")

    def save(self, path: str, *, schema: Optional[dict] = None) -> None:
        doc = self.to_dict()
        self._validate(doc, schema)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".ledger-", suffix=".tmp")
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

    @classmethod
    def load(cls, path: str, *, schema: Optional[dict] = None) -> "RoundLedger":
        if not os.path.isfile(path):
            raise FlowHardFail(f"round ledger not found at {path!r}")
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        cls._validate(doc, schema)
        return cls.from_dict(doc)

    @classmethod
    def load_or_create(cls, path: str, flow_id: str, *,
                       schema: Optional[dict] = None) -> "RoundLedger":
        if os.path.isfile(path):
            led = cls.load(path, schema=schema)
            if led.flow_id != flow_id:
                raise FlowHardFail(
                    f"round ledger flow_id {led.flow_id!r} != {flow_id!r} — "
                    f"wrong run home (fail-closed)")
            return led
        return cls(flow_id=flow_id)

    # ------------------------------------------------------------------ #
    # Per-phase views.
    # ------------------------------------------------------------------ #
    def rounds_for(self, phase: str) -> list[RoundEntry]:
        return [r for r in self.rounds if r.phase == phase]

    def current_findings(self, phase: str) -> dict[str, FindingRecord]:
        """The folded finding state = the LAST snapshot of ``phase`` (id-keyed;
        empty before any round)."""
        rounds = self.rounds_for(phase)
        if not rounds:
            return {}
        return {f.id: f for f in rounds[-1].findings}

    def open_findings(self, phase: str) -> list[FindingRecord]:
        return [f for f in self.current_findings(phase).values()
                if f.status == STATUS_OPEN]

    def open_blocking_ids(self, phase: str) -> list[str]:
        return sorted(f.id for f in self.current_findings(phase).values()
                      if f.blocking)

    def derived_blocking_count(self, phase: str) -> int:
        return sum(1 for f in self.current_findings(phase).values() if f.blocking)

    def new_finding_ids(self, phase: str, round_number: int) -> list[str]:
        """Ids FIRST seen in ``round_number`` (folded identity: a renamed
        re-raise inherits its first_seen_round and is NOT new)."""
        for r in self.rounds_for(phase):
            if r.round == round_number:
                return sorted(f.id for f in r.findings
                              if f.first_seen_round == round_number)
        return []

    def p0_streak_ids(self, phase: str, *, streak: int = 3,
                      min_round_exclusive: int = 0) -> list[str]:
        """Finding ids OPEN at P0 for ≥ ``streak`` CONSECUTIVE trailing rounds
        of ``phase``, counting only rounds strictly after
        ``min_round_exclusive`` (the armed-window baseline; rearm/re_scope
        reset it). Uses the identity-continuous per-record ``open_streak`` —
        an id-stability fold inherits it, so a renamed P0 cannot dodge the
        trigger. Known conservative edge (verification P2-3): the streak
        counts OPEN rounds regardless of severity history, so a finding open
        as P1 that is upgraded to P0 can trip the trigger one round early —
        an earlier human escalation, never a later one (accepted)."""
        rounds = self.rounds_for(phase)
        if not rounds:
            return []
        in_window = rounds[-1].round - min_round_exclusive
        if in_window < streak:
            return []
        return sorted(
            f.id for f in rounds[-1].findings
            if f.severity == "P0" and f.status == STATUS_OPEN
            and min(f.open_streak, in_window) >= streak)

    def truncate_phase_rounds_from(self, phase: str, round_number: int) -> int:
        """Drop ``phase`` rounds with round >= ``round_number`` (crash
        reconciliation: state.json is the atomic single authority — ledger
        rounds recorded past the state's committed progress are an uncommitted
        fold from a crashed step and are REWOUND before the re-run re-folds).
        Returns how many entries were dropped."""
        before = len(self.rounds)
        self.rounds = [r for r in self.rounds
                       if not (r.phase == phase and r.round >= round_number)]
        return before - len(self.rounds)

    # ------------------------------------------------------------------ #
    # Folding one verdict round.
    # ------------------------------------------------------------------ #
    def add_round(self, *, phase: str, round_number: int,
                  findings: list[dict], reported_blocking_count: int,
                  verdict_sha256: str = "",
                  close_unraised: bool = True) -> RoundEntry:
        """Fold one verdict's findings into a new round snapshot.

        ``close_unraised=True`` (the plan_review-loop rule): a previously-OPEN
        finding the reviewer no longer raises against the revised plan is
        FIXED (the revision addressed it). The QA loop passes False — there,
        only an accepted triage closes a finding (Cluster D).

        The returned entry carries the ENGINE-DERIVED blocking count; the
        CALLER cross-checks it against the verdict's self-report and decides
        whether to persist (mismatch ⇒ gate_hard_fail, never persisted).
        """
        if phase not in (PHASE_PLAN_REVIEW, PHASE_QA):
            raise FlowHardFail(f"unknown ledger phase {phase!r}")
        expected = len(self.rounds_for(phase)) + 1
        if round_number != expected:
            raise FlowHardFail(
                f"ledger {phase} round {round_number} out of order "
                f"(expected {expected})")
        prev = {fid: FindingRecord(**{**f.__dict__})
                for fid, f in self.current_findings(phase).items()}
        # The id-stability fallback compares each UNSEEN finding's
        # (severity, first-evidence-file, category) against the PREVIOUS
        # snapshot's recorded key components — evidence_file/category are
        # persisted on every FindingRecord exactly so the fallback survives a
        # process restart between rounds (see the fold loop below).
        raised_ids: set[str] = set()
        consumed_old: set[str] = set()
        snapshot: dict[str, FindingRecord] = dict(prev)

        for f in findings:
            fid = str(f.get("id", ""))
            sev = str(f.get("severity", ""))
            ev_file = _first_evidence_file(f)
            category = str(f.get("category", ""))
            if not fid:
                raise FlowHardFail(f"{phase} verdict finding without an id")
            if fid in snapshot:
                rec = snapshot[fid]
                # Re-raise: a rejected finding coming back is CONTESTED
                # (deadlock fuel, QA loop); anything else re-opens.
                rec.status = (STATUS_CONTESTED
                              if rec.status == STATUS_REJECTED else STATUS_OPEN)
                rec.severity = sev
                rec.evidence_file = ev_file
                rec.category = category
                raised_ids.add(fid)
                continue
            # Unseen id — id-stability fallback: (severity, first-evidence-
            # file, category) against OPEN findings not re-raised this round.
            # Conservative: fold ONLY on an unambiguous single match.
            candidates = [
                old for old_id, old in snapshot.items()
                if old_id not in raised_ids and old_id not in consumed_old
                and old.status == STATUS_OPEN and old.severity == sev
                and old.evidence_file and old.evidence_file == ev_file
                and old.category == category]
            if len(candidates) == 1:
                old = candidates[0]
                consumed_old.add(old.id)
                del snapshot[old.id]
                snapshot[fid] = FindingRecord(
                    id=fid, severity=sev, status=STATUS_OPEN,
                    first_seen_round=old.first_seen_round,
                    evidence_file=ev_file, category=category,
                    open_streak=old.open_streak)  # identity continuity
                raised_ids.add(fid)
                continue
            snapshot[fid] = FindingRecord(
                id=fid, severity=sev, status=STATUS_OPEN,
                first_seen_round=round_number, evidence_file=ev_file,
                category=category)
            raised_ids.add(fid)

        if close_unraised:
            for fid, rec in snapshot.items():
                if fid not in raised_ids and rec.status == STATUS_OPEN:
                    rec.status = STATUS_FIXED

        for rec in snapshot.values():
            rec.open_streak = (rec.open_streak + 1
                               if rec.status == STATUS_OPEN else 0)

        ordered = sorted(snapshot.values(),
                         key=lambda r: (r.first_seen_round, r.id))
        derived = sum(1 for r in ordered if r.blocking)
        entry = RoundEntry(
            round=round_number, phase=phase, findings=ordered,
            derived_blocking_count=derived,
            reported_blocking_count=int(reported_blocking_count),
            verdict_sha256=verdict_sha256)
        self.rounds.append(entry)
        return entry

    def set_status(self, phase: str, finding_id: str, status: str, *,
                   rationale: str = "", commit_ref: str = "") -> None:
        """Mutate one finding in the CURRENT snapshot (triage dispositions /
        human arbitration — Cluster D consumes this; unknown ids fail closed)."""
        if status not in FINDING_STATUSES:
            raise FlowHardFail(f"unknown finding status {status!r}")
        rounds = self.rounds_for(phase)
        if not rounds:
            raise FlowHardFail(f"no {phase} rounds — nothing to disposition")
        for rec in rounds[-1].findings:
            if rec.id == finding_id:
                rec.status = status
                if rationale:
                    rec.rationale = rationale
                if commit_ref:
                    rec.commit_ref = commit_ref
                rounds[-1].derived_blocking_count = sum(
                    1 for f in rounds[-1].findings if f.blocking)
                return
        raise FlowHardFail(
            f"disposition for unknown finding id {finding_id!r} in {phase} "
            f"round {rounds[-1].round} (fail-closed)")

    # ------------------------------------------------------------------ #
    # Scope manifest + environment fixtures.
    # ------------------------------------------------------------------ #
    def set_scope_manifest(self, *, plan_sha256: str = "",
                           do_not_touch: Optional[list] = None,
                           deliberately_not_delivered: Optional[list] = None,
                           locked_decisions: Optional[list] = None) -> None:
        manifest: dict = {}
        if plan_sha256:
            manifest["plan_sha256"] = plan_sha256
        if do_not_touch is not None:
            manifest["do_not_touch"] = [str(x) for x in do_not_touch]
        if deliberately_not_delivered is not None:
            manifest["deliberately_not_delivered"] = [
                str(x) for x in deliberately_not_delivered]
        if locked_decisions is not None:
            manifest["locked_decisions"] = [str(x) for x in locked_decisions]
        self.scope_manifest = manifest

    def add_env_fixture(self, fixture_id: str, note: str) -> None:
        for e in self.env_fixtures:
            if e.get("id") == fixture_id:
                e["note"] = note
                return
        self.env_fixtures.append({"id": fixture_id, "note": note})

    # ------------------------------------------------------------------ #
    # The prompt projection (what a human used to re-paste every round).
    # ------------------------------------------------------------------ #
    def render_for_prompt(self, phase: str) -> str:
        rounds = self.rounds_for(phase)
        lines: list[str] = ["### Round history (engine round-ledger — authoritative)",
                            ""]
        if not rounds:
            lines.append(f"No {phase} rounds have run yet.")
        else:
            lines += [
                "| Round | Findings (id [sev] status) | Dispositions this round "
                "| Open blocking after |",
                "|---|---|---|---|",
            ]
            prev_status: dict[str, str] = {}
            for r in rounds:
                cells = "; ".join(
                    f"{f.id} [{f.severity}] {f.status}" for f in r.findings) or "—"
                moves: list[str] = []
                for f in r.findings:
                    before = prev_status.get(f.id)
                    if before is None:
                        moves.append(f"{f.id} new")
                    elif before != f.status:
                        moves.append(f"{f.id} {before}→{f.status}")
                lines.append(
                    f"| {r.round} | {cells} | {'; '.join(moves) or '—'} "
                    f"| {r.derived_blocking_count} |")
                prev_status = {f.id: f.status for f in r.findings}
            open_now = sorted(self.open_findings(phase),
                              key=lambda f: (f.first_seen_round, f.id))
            lines.append("")
            if open_now:
                lines.append("Open findings (address each one, or respond to it "
                             "explicitly):")
                lines += [
                    f"- {f.id} [{f.severity}] first seen R{f.first_seen_round}"
                    for f in open_now]
            else:
                lines.append("No findings are currently open.")
        if self.scope_manifest:
            lines += ["", "Scope manifest (engine-enforced envelope):"]
            sm = self.scope_manifest
            if sm.get("plan_sha256"):
                lines.append(f"- plan sha256: `{sm['plan_sha256']}`")
            for key, label in (("locked_decisions", "locked decisions"),
                               ("do_not_touch", "do_not_touch"),
                               ("deliberately_not_delivered",
                                "deliberately not delivered")):
                if sm.get(key):
                    lines.append(f"- {label}:")
                    lines += [f"  - {item}" for item in sm[key]]
        if self.env_fixtures:
            lines += ["", "Environment fixtures / known pitfalls:"]
            lines += [f"- {e['id']}: {e['note']}" for e in self.env_fixtures]
        return "\n".join(lines) + "\n"


__all__ = [
    "RoundLedger",
    "RoundEntry",
    "FindingRecord",
    "verdict_sha256",
    "LEDGER_SCHEMA_ID",
    "LEDGER_FILENAME",
    "PHASE_PLAN_REVIEW",
    "PHASE_QA",
    "STATUS_OPEN",
    "STATUS_FIXED",
    "STATUS_REJECTED",
    "STATUS_CONTESTED",
    "STATUS_RESOLVED",
    "BLOCKING_SEVERITIES",
]
