#!/usr/bin/env python3
"""flow.scope_guard — the mechanical deliver/triage scope gate
(flow-orchestration PLAN §4.1 scope_guard.py / §4.2 deliver_pending scope 闸 /
R2 P0-3 per-operation AND cumulative deltas; flow-loop.md §4.3 #4).

Given a repo, a baseline commit, and HEAD, produce the FULL change set —

- the COMMITTED range diff ``baseline..HEAD`` with ``--no-renames``
  (deterministic: a rename enumerates as delete + add, both paths checked;
  submodule/gitlink and symlink mode changes are detected off the raw modes);
- the WORKING-TREE delta: staged / unstaged / untracked (reuses the quickfix
  guard's porcelain-v2 enumeration — both sides of a worktree rename, symlink
  and nested-repo/gitlink detection included; ``.gitignore``d paths are not
  enumerated, same honest blind spot as the quickfix guard)

— and check EVERY touched path against the plan's ``do_not_touch`` globs plus
the protected surfaces (the quickfix policy ``mandatory_surfaces`` baseline ∪
the flow artifact surfaces). Violations come back STRUCTURED (path + the
matched glob / surface id) for the checkpoint body, CLASSIFIED by tier
(``redline_hits``): a protected-BASELINE hit routes to the
``forbidden_list_redline`` checkpoint (revert/abort only, flow-loop.md §4.3
#5); charter-scope hits (do_not_touch, symlink/gitlink conservatism) route to
``scope_deviation``; on mixed hits redline wins (strictest).

Baselines: Cluster C calls this with ``state.pre_deliver_baseline`` (the
signed-plan epoch baseline, recorded right after the engine's PLAN audit
commit). Cluster D reuses the SAME function for triage rounds — the
per-operation delta (round baseline..HEAD) and the CUMULATIVE delta
(pre_deliver_baseline..HEAD) are two calls with different baselines.

PROTECTED-SURFACE SET (drift note): the quickfix baseline is loaded through
``quickfix.policy.load_protected`` (schema-validated, fail-closed) and the two
flow artifact surfaces mirror ``charter_validator._FLOW_PROTECTED_SURFACES``
(G1's allowlist-overlap check) — the validator helper is module-private and
parses leniently for report aggregation, so the set is MIRRORED here rather
than imported; ``test_deliver`` pins the two tuples equal (drift guard).

Fail-closed posture: an unparseable glob, a missing/invalid policy file, a
baseline that is not an ancestor of HEAD (rewritten history / reset), and any
git failure all raise ``FlowHardFail`` — the gate never "best-efforts" past a
surface it cannot verify. Symlink and submodule/gitlink CHANGES are automatic
violations (quickfix conservatism: a retargeted link or nested repo can smuggle
content past path globs); a human extends scope if one is genuinely intended.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Optional, Sequence, Union

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

from quickfix.errors import GlobError, QuickfixError  # noqa: E402
from quickfix.globmatch import Glob  # noqa: E402
from quickfix.guard import _status_entries  # noqa: E402,SLF001 — deliberate reuse of the guard's porcelain-v2 enumeration (single change-set parser, no fork)
from quickfix.policy import ProtectedSurfaces, load_protected  # noqa: E402
from quickfix.globmatch import NamedGlobs  # noqa: E402

try:
    from .state import FlowHardFail  # noqa: E402
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from state import FlowHardFail  # noqa: E402

SYMLINK_MODE = "120000"
GITLINK_MODE = "160000"

#: Flow artifact surfaces protected IN ADDITION to the quickfix baseline —
#: MIRROR of charter_validator._FLOW_PROTECTED_SURFACES (drift-guarded in
#: test_deliver; see the module docstring for why mirrored, not imported).
FLOW_PROTECTED_SURFACES: tuple[tuple[str, str], ...] = (
    ("flow_plan_docs", "docs/plans/**"),
    ("flow_engine_state", ".orchestrator/flow/**"),
)

_QUICKFIX_POLICY_RELPATH = os.path.join(
    "governance", "quickfix-protected-surfaces.policy.yaml")
_QUICKFIX_SCHEMA_RELPATH = os.path.join(
    "schemas", "quickfix-protected-surfaces.schema.json")

#: Bound per-list rendering in the checkpoint body (full lists stay in the
#: structured result / audit payload).
_RENDER_CAP = 50


def _find_framework_root(start: str = _ENGINE_KIT_DIR) -> Optional[str]:
    """Walk up to the repo root that carries the quickfix policy file."""
    cur = start
    while True:
        if os.path.isfile(os.path.join(cur, _QUICKFIX_POLICY_RELPATH)):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def load_flow_protected(
        framework_root: Optional[str] = None) -> ProtectedSurfaces:
    """The flow gate's protected-surface set: quickfix policy
    ``mandatory_surfaces`` (schema-validated, fail-closed) ∪ the flow artifact
    surfaces. Cluster D's QA allowlist gate reuses this loader."""
    root = framework_root or _find_framework_root()
    if not root:
        raise FlowHardFail(
            "quickfix protected-surfaces policy not found above engine-kit/ — "
            "the scope gate cannot run without its protected baseline "
            "(fail-closed)")
    try:
        base = load_protected(
            os.path.join(root, _QUICKFIX_POLICY_RELPATH),
            os.path.join(root, _QUICKFIX_SCHEMA_RELPATH))
    except Exception as exc:  # noqa: BLE001 - PolicyError etc: refuse loudly
        raise FlowHardFail(
            f"quickfix protected-surfaces policy unusable: {exc} (fail-closed)")
    named = list(base._named)  # noqa: SLF001 — extend the compiled set in place
    for sid, glob in FLOW_PROTECTED_SURFACES:
        named.append(NamedGlobs(sid, [glob], "flow artifact surface"))
    return ProtectedSurfaces(named, base.semantic)


def compile_do_not_touch(
        patterns: Sequence[str]) -> list[tuple[str, Glob]]:
    """Compile the plan's do_not_touch globs, keeping the source pattern for
    violation reporting. Fail-closed on any glob outside the safe subset."""
    out: list[tuple[str, Glob]] = []
    for pat in patterns:
        try:
            out.append((str(pat), Glob(str(pat))))
        except GlobError as exc:
            raise FlowHardFail(
                f"signed-plan do_not_touch glob {pat!r} is not in the safe "
                f"subset ({exc}) — the scope gate cannot enforce it "
                f"(fail-closed)")
    return out


def _git_out(repo_dir: str, args: Sequence[str]) -> str:
    proc = subprocess.run(["git", "-C", repo_dir, *args],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise FlowHardFail(
            f"git {' '.join(args)} failed in {repo_dir!r}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


@dataclass
class ScopeCheckResult:
    """The structured scope-gate outcome (checkpoint-body material)."""

    baseline_oid: str
    head_oid: str
    committed: list[str] = field(default_factory=list)
    worktree: list[str] = field(default_factory=list)
    do_not_touch_hits: list[dict] = field(default_factory=list)   # {path, glob}
    protected_hits: list[dict] = field(default_factory=list)      # {path, surface}
    special_changes: list[dict] = field(default_factory=list)     # {kind, path}

    @property
    def touched(self) -> list[str]:
        return sorted(set(self.committed) | set(self.worktree))

    @property
    def ok(self) -> bool:
        return not (self.do_not_touch_hits or self.protected_hits
                    or self.special_changes)

    def summary_line(self) -> str:
        bits = []
        if self.do_not_touch_hits:
            bits.append(f"{len(self.do_not_touch_hits)} do_not_touch hit(s)")
        if self.protected_hits:
            bits.append(f"{len(self.protected_hits)} protected-surface hit(s)")
        if self.special_changes:
            bits.append(
                f"{len(self.special_changes)} symlink/gitlink change(s)")
        return "; ".join(bits) or "clean"

    def render_md(self) -> str:
        """Human-readable diff summary for the scope_deviation checkpoint."""
        def cap(rows: list[str]) -> list[str]:
            if len(rows) <= _RENDER_CAP:
                return rows
            return rows[:_RENDER_CAP] + [f"- … (+{len(rows) - _RENDER_CAP} more)"]

        lines = [
            f"Change set `{self.baseline_oid[:12]}..{self.head_oid[:12]}` "
            f"(+ working tree): {len(self.committed)} committed path(s), "
            f"{len(self.worktree)} working-tree path(s).",
            "",
        ]
        if self.do_not_touch_hits:
            lines.append("**do_not_touch violations** (signed-plan envelope):")
            lines += cap([f"- `{h['path']}` matched `{h['glob']}`"
                          for h in self.do_not_touch_hits])
            lines.append("")
        if self.protected_hits:
            lines.append("**Protected-surface violations**:")
            lines += cap([f"- `{h['path']}` hit surface `{h['surface']}`"
                          for h in self.protected_hits])
            lines.append("")
        if self.special_changes:
            lines.append("**Symlink / submodule (gitlink) changes** "
                         "(automatic escalation — globs cannot vouch for "
                         "link/nested-repo content):")
            lines += cap([f"- {s['kind']}: `{s['path']}`"
                          for s in self.special_changes])
            lines.append("")
        lines.append("Touched paths:")
        lines += cap([f"- `{p}`" for p in self.touched] or ["- (none)"])
        return "\n".join(lines)


def collect_committed(
        repo_dir: str, baseline_oid: str
) -> tuple[list[str], list[dict]]:
    """Enumerate the committed range ``baseline..HEAD``: ``(paths, specials)``.

    ``--no-renames`` keeps the enumeration free of the similarity heuristic
    (deterministic; a rename shows as its delete + add). Specials are symlink /
    gitlink mode changes read off the raw old/new modes. FAIL-CLOSED when the
    baseline is not an ancestor of HEAD (rewritten history / reset — the range
    diff would silently under-report)."""
    proc = subprocess.run(
        ["git", "-C", repo_dir, "merge-base", "--is-ancestor",
         baseline_oid, "HEAD"],
        capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise FlowHardFail(
            f"scope baseline {baseline_oid[:12]} is not an ancestor of HEAD — "
            f"history was rewritten or reset past the baseline (fail-closed)"
            + (f": {proc.stderr.strip()}" if proc.stderr.strip() else ""))
    raw = _git_out(repo_dir, ["diff", "--raw", "-z", "--no-renames",
                              baseline_oid, "HEAD"])
    paths: list[str] = []
    specials: list[dict] = []
    tokens = raw.split("\0")
    i = 0
    while i < len(tokens):
        meta = tokens[i]
        if not meta:
            i += 1
            continue
        if not meta.startswith(":") or i + 1 >= len(tokens):
            raise FlowHardFail(
                f"unrecognized git diff --raw record {meta!r} (fail-closed)")
        parts = meta[1:].split(" ")
        old_mode, new_mode = parts[0], parts[1]
        path = tokens[i + 1]
        paths.append(path)
        if SYMLINK_MODE in (old_mode, new_mode):
            specials.append({"kind": "symlink", "path": path})
        if GITLINK_MODE in (old_mode, new_mode):
            specials.append({"kind": "gitlink", "path": path})
        i += 2
    return paths, specials


def collect_worktree(repo_dir: str) -> tuple[list[str], list[dict]]:
    """Enumerate the working-tree delta (staged/unstaged/untracked, both sides
    of a rename) via the quickfix guard's porcelain-v2 parser; symlink /
    nested-repo(gitlink) detection mirrors quickfix.guard.check."""
    paths: list[str] = []
    specials: list[dict] = []
    try:
        entries = list(_status_entries(repo_dir))
    except QuickfixError as exc:
        raise FlowHardFail(f"working-tree enumeration failed: {exc}")
    for e in entries:
        modes = e["modes"]
        is_symlink = SYMLINK_MODE in modes
        is_gitlink = GITLINK_MODE in modes
        entry_paths = [p for p in e["paths"] if p]
        for p in entry_paths:
            paths.append(p)
            full = os.path.join(repo_dir, p)
            if os.path.islink(full):
                is_symlink = True
            elif os.path.isdir(full):
                # An untracked dir git refused to recurse into is a nested
                # repo / would-be gitlink — conservative escalation (guard.py).
                is_gitlink = True
        if is_symlink:
            specials.append({"kind": "symlink", "path": "|".join(entry_paths)})
        if is_gitlink:
            specials.append({"kind": "gitlink", "path": "|".join(entry_paths)})
    return paths, specials


def check_scope(
        repo_dir: str,
        baseline_oid: str,
        *,
        do_not_touch: Union[Sequence[str], Sequence[tuple[str, Glob]]],
        protected: ProtectedSurfaces,
        include_worktree: bool = True) -> ScopeCheckResult:
    """The mechanical scope gate over ONE delta (PLAN §4.2 scope 闸).

    ``do_not_touch`` accepts raw patterns or the pre-compiled
    ``compile_do_not_touch`` output. Every touched path (committed range +
    working tree) is checked against every do_not_touch glob (first matching
    pattern reported) and the protected surfaces; symlink/gitlink changes are
    automatic violations. The result is structured for the checkpoint body."""
    compiled: list[tuple[str, Glob]]
    if do_not_touch and isinstance(do_not_touch[0], tuple):
        compiled = list(do_not_touch)  # type: ignore[arg-type]
    else:
        compiled = compile_do_not_touch([str(p) for p in do_not_touch])

    head_oid = _git_out(repo_dir, ["rev-parse", "HEAD"]).strip()
    committed, specials = collect_committed(repo_dir, baseline_oid)
    worktree: list[str] = []
    if include_worktree:
        wt_paths, wt_specials = collect_worktree(repo_dir)
        worktree = wt_paths
        specials = specials + wt_specials

    res = ScopeCheckResult(baseline_oid=baseline_oid, head_oid=head_oid,
                           committed=sorted(set(committed)),
                           worktree=sorted(set(worktree)))
    seen_specials: set[tuple[str, str]] = set()
    for s in specials:
        key = (s["kind"], s["path"])
        if key not in seen_specials:
            seen_specials.add(key)
            res.special_changes.append(dict(s))
    for path in res.touched:
        for pattern, glob in compiled:
            if glob.matches(path):
                res.do_not_touch_hits.append({"path": path, "glob": pattern})
                break
        sid = protected.match(path)
        if sid:
            res.protected_hits.append({"path": path, "surface": sid})
    return res


def redline_hits(res: ScopeCheckResult) -> list[dict]:
    """Tier-0 classification of a scope-gate result (flow-loop.md §4.3 #5,
    G2 verification P1-1): the hits that MUST route to the
    ``forbidden_list_redline`` checkpoint (revert_and_resume / abort ONLY — no
    extension path) instead of ``scope_deviation`` — any touch of the
    protected BASELINE (quickfix ``mandatory_surfaces`` ∪ the flow artifact
    surfaces, i.e. exactly the ``load_flow_protected`` set the deliver/triage
    gates pass in). Charter-scope hits (``do_not_touch``) and symlink/gitlink
    conservatism stay ``scope_deviation`` territory (a human may legitimately
    extend the envelope over those); on MIXED hits the caller fires redline
    (strictest wins). A special change AT a protected path appears in
    ``protected_hits`` too, so it classifies as redline automatically.
    QA-side Tier-0 writes are NOT routed here — they surface through the
    per-round allowlist gate as ``qa_allowlist_violation`` (quarantine + the
    revert remedy; stated in flow-loop.md §4.3 #5)."""
    return list(res.protected_hits)


__all__ = [
    "FLOW_PROTECTED_SURFACES",
    "ScopeCheckResult",
    "load_flow_protected",
    "compile_do_not_touch",
    "collect_committed",
    "collect_worktree",
    "check_scope",
    "redline_hits",
]
