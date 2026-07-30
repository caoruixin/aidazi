#!/usr/bin/env python3
"""flow.allowlist — per-round QA write-allowlist gate + round-baseline
management (flow-orchestration PLAN §4.1 allowlist.py / §4.4 QA 写清单（按轮）;
flow-loop.md §4.3 qa_allowlist_violation).

Three surfaces, all fail-closed:

- ``capture_round_baseline(engine)``: the NEXT QA round's baseline = the
  current CLEAN-tree workspace fingerprint (round 1 = post-deliver clean HEAD,
  captured by Cluster C; later rounds = the post-accepted-triage-commit clean
  HEAD, captured here). A dirty tree — one shared notion of dirty,
  ``state.worktree_status`` — is a hard fail (commits are the delivery unit).

- ``assert_head_equals_baseline(engine)``: EXACT ``head_oid`` AND
  ``symbolic_ref`` equality against the recorded round baseline (R3 P0-2 /
  R2 P0-1). Asserted BEFORE the QA spawn and AGAIN after it, BEFORE the
  verdict is consumed — the quickfix guard only counts ``baseline..HEAD``
  commits, so a ``git reset --hard <ancestor>`` would present 0 commits + a
  clean tree and silently erase delivered content. Backward reset, rewritten
  history (amend), a detached HEAD, and a same-OID branch switch are ALL
  rejected.

- ``check_qa_writes(engine)``: post-hoc write gate for the round —
  ``quickfix.guard.check(repo, round_baseline_head, allowed, protected)``
  where ``allowed`` = the EFFECTIVE charter ``tooling.qa.write_allowlist``
  (the latest signed ``allowlist_extension`` signoff delta REPLACES the
  charter list — extended authority is chain-signed, PLAN §4.4) + the
  engine-injected report-dir glob, and ``protected`` = the quickfix policy
  ``mandatory_surfaces`` ∪ the flow artifact surfaces (``docs/plans/**`` and
  the flow engine state/signoff/ledger paths — deliberately NARROWER than the
  validator's anchored ``.orchestrator/flow/**`` so the engine-owned QA
  report dir itself is writable) ∪ charter ``tooling.qa.do_not_touch`` (the
  G1 validator's runtime-note contract: the runtime gate matches the static
  declaration). staged / unstaged / untracked / rename / symlink / gitlink /
  unexpected-commit are all covered by the guard. Known honest blind spot:
  ``.gitignore``d paths are not enumerated (same as the quickfix lane).
"""

from __future__ import annotations

import os
import sys
from typing import Any, Optional, Sequence

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

from quickfix import guard as quickfix_guard  # noqa: E402
from quickfix.errors import GlobError, QuickfixError  # noqa: E402
from quickfix.globmatch import Glob, NamedGlobs  # noqa: E402
from quickfix.guard import GuardResult  # noqa: E402
from quickfix.policy import ProtectedSurfaces  # noqa: E402

try:
    from . import scope_guard  # noqa: E402
    from .state import _path_content_sha  # noqa: E402,SLF001 — same content-hash the fingerprint's untracked entries use (inventory must match it)
    from .state import (  # noqa: E402
        FlowHardFail, WorkspaceFingerprint, workspace_fingerprint,
        worktree_status)
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    import scope_guard  # noqa: E402
    from state import _path_content_sha  # noqa: E402,SLF001
    from state import (  # noqa: E402
        FlowHardFail, WorkspaceFingerprint, workspace_fingerprint,
        worktree_status)

#: Where a flow's QA rounds live inside the run home (report dir per round).
QA_ROUNDS_SUBDIR = os.path.join("rounds", "qa")

#: The engine-owned artifacts inside a run home that the QA gate protects
#: (everything EXCEPT rounds/** — the QA report dir must stay writable).
_ENGINE_STATE_SUFFIXES: tuple[str, ...] = (
    "state.json",
    "signoff.json",
    "round-ledger.json",
    "requirement.snapshot.md",
    "plan-commit.index",
    "audit/**",
    "checkpoints/**",
    "eval/**",
)

#: Charter allowlist shapes that mean "everything" (mirror of
#: charter_validator._ALLOWLIST_FORBIDDEN_GLOBS — the runtime gate refuses
#: them too, so an engine-level charter cannot smuggle a non-allowlist).
FORBIDDEN_ALLOWLIST_GLOBS: frozenset[str] = frozenset(
    {"**", "*", "/", ".", "./", "/**", "./**", "**/*", "/*"})


def _run_dir_repo_rel(engine: Any) -> Optional[str]:
    """The run dir as a repo-relative POSIX path, or None when it lives
    outside the repo (then its files are invisible to git anyway)."""
    rel = os.path.relpath(engine.run_dir, engine.repo_dir)
    if rel == "." or rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def qa_report_dir(engine: Any, round_number: int) -> str:
    """Absolute path of ONE round's report dir (created by the caller)."""
    return os.path.join(engine.run_dir, QA_ROUNDS_SUBDIR,
                        f"round-{round_number:02d}")


def qa_report_glob(engine: Any) -> str:
    """The engine-injected report-dir allowlist glob: the ACTUAL run dir's
    rounds/qa/** when the run home is inside the repo, else the canonical
    ``.orchestrator/flow/<flow_id>/rounds/qa/**`` (defensive — an
    out-of-repo run home is git-invisible, the glob then admits nothing)."""
    rel = _run_dir_repo_rel(engine)
    if rel is not None:
        return f"{rel}/rounds/qa/**"
    return f".orchestrator/flow/{engine.flow_id}/rounds/qa/**"


def flow_engine_state_globs(engine: Any) -> list[str]:
    """The engine-state protected globs for the QA gate: the canonical
    ``.orchestrator/flow/*/<artifact>`` set PLUS the same suffixes under the
    ACTUAL run dir when it is repo-relative (a custom --run-dir inside the
    repo is protected too)."""
    globs = [f".orchestrator/flow/*/{sfx}" for sfx in _ENGINE_STATE_SUFFIXES]
    rel = _run_dir_repo_rel(engine)
    if rel is not None:
        for sfx in _ENGINE_STATE_SUFFIXES:
            g = f"{rel}/{sfx}"
            if g not in globs:
                globs.append(g)
    return globs


def effective_write_allowlist(engine: Any) -> list[str]:
    """The LIVE QA write allowlist: charter ``tooling.qa.write_allowlist``,
    REPLACED by the content of the latest signed ``allowlist_extension``
    signoff delta (its content is the COMPLETE post-change allowlist —
    R2 P0-4). No allowlist at all ⇒ FlowHardFail (the engine refuses to spawn
    QA without one — PLAN §4.4)."""
    charter_wl = (((engine.charter.get("tooling") or {}).get("qa"))
                  or {}).get("write_allowlist")
    wl = [str(g) for g in charter_wl] if isinstance(charter_wl, list) else []
    try:
        from . import signoff as flow_signoff  # noqa: E402
    except ImportError:  # pragma: no cover - script execution
        import signoff as flow_signoff  # noqa: E402
    if engine.state is not None and engine.state.signoff_ref:
        doc = flow_signoff.load_signoff(engine)
        problem = flow_signoff.verify_chain(doc)
        if problem is not None:
            raise FlowHardFail(
                f"signoff delta chain unusable while resolving the effective "
                f"QA write allowlist: {problem} (fail-closed)")
        for delta in doc.get("deltas") or []:
            if delta.get("kind") == "allowlist_extension":
                content = (delta.get("content") or {}).get("write_allowlist")
                if not isinstance(content, list) or not content:
                    raise FlowHardFail(
                        "allowlist_extension delta without a complete "
                        "write_allowlist content (fail-closed)")
                wl = [str(g) for g in content]
    if not wl:
        raise FlowHardFail(
            "flow charter carries no tooling.qa.write_allowlist — the engine "
            "refuses to spawn QA without a write allowlist (PLAN §4.4, "
            "fail-closed)")
    return wl


def compile_allowlist(patterns: Sequence[str]) -> list[Glob]:
    """Compile the effective allowlist + engine glob into quickfix Globs.
    Fail-closed on any pattern outside the safe subset or any whole-repo
    shape (an unenforceable allowlist is no allowlist)."""
    out: list[Glob] = []
    for pat in patterns:
        norm = str(pat).strip().rstrip("/")
        if not norm or norm in FORBIDDEN_ALLOWLIST_GLOBS:
            raise FlowHardFail(
                f"QA write-allowlist entry {pat!r} matches the whole repo (or "
                f"nothing) — not an allowlist (fail-closed)")
        try:
            out.append(Glob(norm))
        except GlobError as exc:
            raise FlowHardFail(
                f"QA write-allowlist entry {pat!r} is not in the safe glob "
                f"subset ({exc}) — the gate cannot enforce it (fail-closed)")
    return out


def qa_protected_surfaces(engine: Any,
                          do_not_touch: Sequence[str] = ()) -> ProtectedSurfaces:
    """The QA gate's ProtectedSurfaces: quickfix policy mandatory_surfaces ∪
    flow artifact surfaces (signed plan docs + engine state paths, NARROW so
    the report dir stays writable) ∪ charter qa.do_not_touch (the validator's
    runtime-note contract)."""
    # Load the quickfix baseline directly (scope_guard.load_flow_protected
    # appends the BLANKET .orchestrator/flow/** surface, which would condemn
    # the engine-owned QA report dir — build the narrow set here instead).
    root = scope_guard._find_framework_root()  # noqa: SLF001 - shared locator
    if not root:
        raise FlowHardFail(
            "quickfix protected-surfaces policy not found above engine-kit/ — "
            "the QA write gate cannot run without its protected baseline "
            "(fail-closed)")
    from quickfix.policy import load_protected  # noqa: E402
    try:
        base = load_protected(
            os.path.join(root, "governance",
                         "quickfix-protected-surfaces.policy.yaml"),
            os.path.join(root, "schemas",
                         "quickfix-protected-surfaces.schema.json"))
    except Exception as exc:  # noqa: BLE001 - PolicyError etc: refuse loudly
        raise FlowHardFail(
            f"quickfix protected-surfaces policy unusable: {exc} (fail-closed)")
    named = list(base._named)  # noqa: SLF001 - extend the compiled set in place
    try:
        named.append(NamedGlobs("flow_plan_docs", ["docs/plans/**"],
                                "signed plan documents (engine-owned)"))
        named.append(NamedGlobs("flow_engine_state",
                                flow_engine_state_globs(engine),
                                "flow engine state/signoff/ledger/audit"))
        dnt = [str(g).strip().rstrip("/") for g in do_not_touch
               if str(g).strip().rstrip("/")]
        if dnt:
            named.append(NamedGlobs(
                "qa_do_not_touch", dnt,
                "charter-declared functional surface (tooling.qa.do_not_touch)"))
    except GlobError as exc:
        raise FlowHardFail(
            f"QA protected-surface glob not enforceable ({exc}) — fail-closed")
    return ProtectedSurfaces(named, base.semantic)


def capture_round_baseline(engine: Any) -> WorkspaceFingerprint:
    """Capture the NEXT QA round's baseline → ``state.qa_round_baseline``
    (the caller owns the state persist).

    Clean-tree gate with ONE deliberate exemption: uncommitted paths inside
    the effective QA write allowlist (+ the engine report-dir glob) are QA's
    legitimately-uncommitted evidence artifacts — they already passed the
    per-round write gate, QA never commits, and an all-rejected triage
    changes nothing, so demanding full cleanliness would wedge every round
    after the first QA write. ANY other dirt (the triage's own uncommitted
    work) ⇒ FlowHardFail — commits are the delivery unit. The FINGERPRINT
    itself still hashes the FULL workspace (including the exempt artifacts);
    only head_oid + symbolic_ref are asserted between rounds.

    The UNTRACKED exempt artifacts are additionally recorded as the
    ``state.qa_loop.baseline_exempt_paths`` inventory (path → content sha):
    a later ``revert_and_resume`` back to this baseline preserves exactly
    the inventoried paths and deletes every other untracked file — without
    the inventory a fingerprint that hashes exempt artifacts would be an
    UNREPRODUCIBLE revert target (verification P1-1). Tracked-but-modified
    exempt paths stay outside the inventory: ``git reset --hard`` restores
    tracked content, and a genuinely unreproducible target escalates
    through the chassis post-fingerprint check (resumable, never a
    dead-end)."""
    from quickfix.globmatch import matches_any  # noqa: E402 - safe subset
    exempt = compile_allowlist(
        list(effective_write_allowlist(engine)) + [qa_report_glob(engine)])
    dirty: list[str] = []
    inventory: dict[str, str] = {}
    for status, path in worktree_status(engine.repo_dir):
        if not matches_any(path, exempt):
            dirty.append(path)
        elif status == "??":
            inventory[path] = _path_content_sha(engine.repo_dir, path)
    dirty = sorted(set(dirty))
    if dirty:
        shown = ", ".join(dirty[:20])
        if len(dirty) > 20:
            shown += f" (+{len(dirty) - 20} more)"
        raise FlowHardFail(
            f"QA round baseline requires a CLEAN tree except QA-allowlisted "
            f"artifacts (commits are the delivery unit); uncommitted non-QA "
            f"path(s): {shown}")
    fp = workspace_fingerprint(engine.repo_dir)  # strict: detached refused
    engine.state.qa_round_baseline = fp
    if engine.state.qa_loop is None:
        engine.state.qa_loop = {}
    engine.state.qa_loop["baseline_exempt_paths"] = inventory
    return fp


def assert_head_equals_baseline(engine: Any, *, when: str) -> None:
    """EXACT head_oid + symbolic_ref equality against the recorded round
    baseline (PLAN §4.2 qa_pending; R2 P0-1 reset-bypass fix + R3 P0-2 tuple).
    ``when`` labels the assertion site in the failure reason."""
    base = engine.state.qa_round_baseline
    if base is None:
        raise FlowHardFail(
            f"no QA round baseline recorded ({when}) — chassis invariant "
            f"broken (fail-closed)")
    try:
        current = workspace_fingerprint(engine.repo_dir)
    except FlowHardFail as exc:
        raise FlowHardFail(
            f"HEAD/baseline assertion ({when}) failed: {exc.reason}")
    problems: list[str] = []
    if current.head_oid != base.head_oid:
        problems.append(
            f"head_oid {current.head_oid[:12]} != baseline "
            f"{base.head_oid[:12]} (reset / rewritten history)")
    if current.symbolic_ref != base.symbolic_ref:
        problems.append(
            f"symbolic_ref {current.symbolic_ref!r} != baseline "
            f"{base.symbolic_ref!r} (branch switch)")
    if problems:
        raise FlowHardFail(
            f"HEAD no longer equals the QA round baseline ({when}): "
            + "; ".join(problems))


def check_qa_writes(engine: Any) -> GuardResult:
    """Run the post-round allowlist gate against the ROUND baseline. Returns
    the structured quickfix GuardResult (ok / out_of_scope / protected_hits /
    symlink_or_gitlink / unexpected_commits) — the caller routes a violation
    to the qa_allowlist_violation checkpoint."""
    base = engine.state.qa_round_baseline
    if base is None:
        raise FlowHardFail(
            "QA allowlist gate reached without a round baseline (fail-closed)")
    qa_cfg = ((engine.charter.get("tooling") or {}).get("qa")) or {}
    dnt = qa_cfg.get("do_not_touch")
    dnt_list = [str(g) for g in dnt] if isinstance(dnt, list) else []
    allowed = compile_allowlist(
        list(effective_write_allowlist(engine)) + [qa_report_glob(engine)])
    protected = qa_protected_surfaces(engine, dnt_list)
    try:
        return quickfix_guard.check(
            engine.repo_dir, base.head_oid, allowed, protected)
    except QuickfixError as exc:
        raise FlowHardFail(f"QA allowlist gate could not run: {exc} "
                           f"(fail-closed)")


def render_guard_violation_md(res: GuardResult, *, cap: int = 50) -> str:
    """Checkpoint-body rendering of a guard violation (full lists live in the
    structured result / audit payload)."""
    def capped(rows: list[str]) -> list[str]:
        if len(rows) <= cap:
            return rows
        return rows[:cap] + [f"- … (+{len(rows) - cap} more)"]

    lines: list[str] = []
    if res.unexpected_commits:
        lines.append(f"**Unexpected commit(s)**: {res.unexpected_commits} "
                     f"commit(s) ahead of the round baseline — QA never "
                     f"commits (the engine owns no QA commit).")
        lines.append("")
    if res.out_of_scope:
        lines.append("**Writes OUTSIDE the allowlist**:")
        lines += capped([f"- `{p}`" for p in sorted(set(res.out_of_scope))])
        lines.append("")
    if res.protected_hits:
        lines.append("**Protected-surface hits**:")
        lines += capped([f"- `{p}` hit surface `{sid}`"
                         for p, sid in res.protected_hits])
        lines.append("")
    if res.symlink_or_gitlink:
        lines.append("**Symlink / gitlink changes** (automatic escalation):")
        lines += capped([f"- {kind}: `{p}`"
                         for kind, p in res.symlink_or_gitlink])
        lines.append("")
    lines.append("Touched paths this round:")
    lines += capped([f"- `{p}`" for p in sorted(set(res.touched))]
                    or ["- (none)"])
    return "\n".join(lines)


__all__ = [
    "QA_ROUNDS_SUBDIR",
    "FORBIDDEN_ALLOWLIST_GLOBS",
    "qa_report_dir",
    "qa_report_glob",
    "flow_engine_state_globs",
    "effective_write_allowlist",
    "compile_allowlist",
    "qa_protected_surfaces",
    "capture_round_baseline",
    "assert_head_equals_baseline",
    "check_qa_writes",
    "render_guard_violation_md",
]
