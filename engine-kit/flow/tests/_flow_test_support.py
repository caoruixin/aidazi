"""Shared hermetic fixtures for the flow Cluster-A chassis tests: temp git
repos, a deterministic injectable clock, minimal flow charters, and
flow-checkpoint-decision authoring. No network, no real adapters, no wall
clock."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_FLOW_DIR = os.path.dirname(_TESTS_DIR)
_ENGINE_KIT_DIR = os.path.dirname(_FLOW_DIR)
_REPO_ROOT = os.path.dirname(_ENGINE_KIT_DIR)
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

from flow.engine import compute_decision_digest  # noqa: E402

GIT_ID = ("-c", "user.name=flow-test", "-c", "user.email=flow-test@example.com")


def git(repo: str, *args: str) -> str:
    proc = subprocess.run(["git", "-C", repo, *GIT_ID, *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout


def make_git_repo(root: str, name: str = "repo") -> str:
    """A real temp git repo on branch `main` with one tracked file + commit."""
    repo = os.path.join(root, name)
    os.makedirs(os.path.join(repo, "src"), exist_ok=True)
    git_out = subprocess.run(["git", "-C", repo, "init", "-q", "-b", "main"],
                             capture_output=True, text=True)
    if git_out.returncode != 0:  # very old git without -b
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        subprocess.run(["git", "-C", repo, "checkout", "-q", "-b", "main"],
                       check=False)
    with open(os.path.join(repo, "src", "app.py"), "w", encoding="utf-8") as fh:
        fh.write("print('v1')\n")
    with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# fixture\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


class FakeClock:
    """Deterministic injectable clock: every call advances 1s (monotone,
    duplicate-free timestamps for ledger/checkpoint filenames); tests jump
    wall-clock time explicitly via advance()."""

    def __init__(self) -> None:
        self._t = datetime(2026, 7, 30, 0, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> str:
        self._t += timedelta(seconds=1)
        return self._t.isoformat(timespec="seconds").replace("+00:00", "Z")

    def advance(self, *, minutes: float = 0, seconds: float = 0) -> None:
        self._t += timedelta(minutes=minutes, seconds=seconds)


def flow_charter(**over: Any) -> dict:
    """Minimal ENGINE-LEVEL flow charter (the CLI-level validator fixture is
    the shipped template; the engine only requires orchestration_mode + tooling
    routing)."""
    charter = {
        "orchestration_mode": "flow",
        "mission": {"id": "FLOW-T-1", "goal": "test goal"},
        "budget": {"max_wall_clock_minutes": 480},
        "tooling": {
            "plan": {"harness": "mock", "provider": "mock", "model": "m-plan"},
            "plan_review": {"harness": "mock", "provider": "mock",
                            "model": "m-review"},
            "deliver": {"harness": "mock", "provider": "mock",
                        "model": "m-deliver"},
            "qa": {"harness": "mock", "provider": "mock", "model": "m-qa"},
            "eval": {"cmd": "true"},
        },
    }
    charter.update(over)
    return charter


def valid_plan_verdict(round_n: int = 1) -> dict:
    return {
        "schema": "flow-plan-verdict@1",
        "round": round_n,
        "plan_markdown": "# Plan\n\nDo the thing.\n",
        "scope": {"do_not_touch": ["src/**"]},
    }


# --------------------------------------------------------------------------- #
# Cluster B canned-verdict builders (plan loop / signoff tests).
# --------------------------------------------------------------------------- #
def finding(fid: str, severity: str = "P1", *,
            evidence: tuple = ("docs/x.md:10",), **over: Any) -> dict:
    f = {"id": fid, "severity": severity, "evidence": list(evidence),
         "rationale": f"rationale for {fid}", "claim_verified": True,
         "category": "correctness"}
    f.update(over)
    return f


def plan_verdict(round_n: int, *, requested: Optional[list] = None,
                 responses: Optional[list] = None,
                 respond_to: Optional[list] = None,
                 locked: Optional[list] = None,
                 do_not_touch: Optional[list] = None,
                 not_delivered: Optional[list] = None,
                 plan_markdown: Optional[str] = None) -> dict:
    """A schema-valid flow-plan-verdict. ``respond_to`` is sugar: finding ids
    → responses_to_findings entries (RN coverage)."""
    v: dict = {
        "schema": "flow-plan-verdict@1",
        "round": round_n,
        "plan_markdown": plan_markdown or f"# Plan v{round_n}\n\nDo the thing "
                                          f"(revision {round_n}).\n",
        "scope": {"do_not_touch": list(do_not_touch or ["src/legacy/**"]),
                  **({"deliberately_not_delivered": list(not_delivered)}
                     if not_delivered is not None else {})},
    }
    if locked is not None:
        v["locked_decisions"] = list(locked)
    if requested is not None:
        v["requested_skills"] = list(requested)
    entries = list(responses or [])
    for fid in respond_to or []:
        entries.append({"finding_id": fid,
                        "response": f"revision addresses {fid}"})
    if entries:
        v["responses_to_findings"] = entries
    return v


def review_verdict(round_n: int, findings: list, *,
                   decision: Optional[str] = None,
                   blocking: Optional[int] = None) -> dict:
    """A schema-valid flow-plan-review-verdict; decision/blocking default to
    the values CONSISTENT with the findings (tests override to build the
    mismatch/gate cases)."""
    derived = sum(1 for f in findings if f.get("severity") in ("P0", "P1"))
    return {
        "schema": "flow-plan-review-verdict@1",
        "round": round_n,
        "decision": decision if decision is not None
        else ("pass" if derived == 0 else "fail"),
        "blocking_count": blocking if blocking is not None else derived,
        "summary": f"review round {round_n}",
        "findings": list(findings),
    }


# --------------------------------------------------------------------------- #
# Cluster C canned-verdict builders (deliver tests).
# --------------------------------------------------------------------------- #
def deliver_verdict(commit_refs: list, *, summary: str = "delivered",
                    gates: Optional[list] = None,
                    e2e: Optional[dict] = None,
                    known_not_done: Optional[list] = None,
                    blocked: Optional[str] = None) -> dict:
    """A schema-valid flow-deliver-verdict (``blocked`` is the reason string
    for the blocked variant — commit_refs may then be empty)."""
    v: dict = {
        "schema": "flow-deliver-verdict@1",
        "summary": summary,
        "gates": gates if gates is not None else [
            {"name": "pytest", "status": "pass", "output_tail": "1 passed"}],
        "e2e_smoke": e2e if e2e is not None else {
            "performed": False, "description": "no live-runnable surface"},
        "commit_refs": list(commit_refs),
        "known_not_done": list(known_not_done or []),
    }
    if blocked is not None:
        v["blocked"] = {"reason": blocked}
    return v


def committing_deliver(repo: str, files: dict, *,
                       msg: str = "feat(x): deliver",
                       leave_dirty: Optional[dict] = None,
                       **verdict_over: Any):
    """A CALLABLE canned deliver response: writes+commits ``files`` (path →
    content) in ``repo`` at spawn time, optionally leaves ``leave_dirty``
    paths uncommitted, and returns a verdict citing the real commit sha."""
    def _spawn(role: str, prompt: str, schema: dict) -> dict:
        for rel, content in files.items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full) or repo, exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", msg)
        sha = git(repo, "rev-parse", "HEAD").strip()
        for rel, content in (leave_dirty or {}).items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full) or repo, exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
        return deliver_verdict([sha], **verdict_over)
    return _spawn


# --------------------------------------------------------------------------- #
# Cluster D canned-verdict builders (qa loop / triage / ship tests).
# --------------------------------------------------------------------------- #
def qa_charter(*, write_allowlist=("qa/**",), do_not_touch=("src/**",),
               max_rounds: int = 3, **over: Any) -> dict:
    """flow_charter + the QA-loop tooling surface (allowlist / declared
    functional surface / round cap) Cluster D requires."""
    charter = flow_charter(**over)
    qa = charter["tooling"]["qa"]
    qa["write_allowlist"] = list(write_allowlist)
    qa["do_not_touch"] = list(do_not_touch)
    qa["loop"] = {"max_rounds": max_rounds}
    return charter


def qa_finding(fid: str, severity: str = "P0", *,
               evidence: tuple = ("src/app.py:1",), **over: Any) -> dict:
    f = {"id": fid, "severity": severity, "evidence": list(evidence),
         "repro": f"pytest -k {fid} -> FAILED (real tail)",
         "rationale": f"rationale for {fid}"}
    f.update(over)
    return f


def qa_verdict(round_n: int, findings: list, *,
               decision: Optional[str] = None,
               blocking: Optional[int] = None,
               artifacts: Optional[list] = None,
               false_positives: Optional[list] = None,
               tests_added: Optional[list] = None,
               env_failures: Optional[list] = None) -> dict:
    """A schema-valid flow-qa-verdict; decision/blocking default to values
    CONSISTENT with the findings (tests override to build the gate cases)."""
    derived = sum(1 for f in findings if f.get("severity") in ("P0", "P1"))
    v: dict = {
        "schema": "flow-qa-verdict@1",
        "round": round_n,
        "decision": decision if decision is not None
        else ("pass" if derived == 0 else "fail"),
        "blocking_count": blocking if blocking is not None else derived,
        "summary": f"qa round {round_n}",
        "findings": list(findings),
        "investigated_false_positives": list(false_positives or []),
        "environmental_failures": list(env_failures or []),
    }
    if artifacts is not None:
        v["artifacts"] = list(artifacts)
    if tests_added is not None:
        v["tests_added"] = list(tests_added)
    return v


def acting_qa(repo: str, verdict: Any, *, files: Optional[dict] = None,
              git_ops: Optional[list] = None):
    """A CALLABLE canned QA response: writes ``files`` (path → content,
    UNCOMMITTED — QA never commits) and runs optional raw ``git_ops`` (the
    violation / baseline-tamper scenarios) in ``repo`` at spawn time, then
    returns ``verdict`` (a dict, or a callable for late binding)."""
    def _spawn(role: str, prompt: str, schema: dict) -> dict:
        for rel, content in (files or {}).items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full) or repo, exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
        for op in git_ops or []:
            git(repo, *op)
        return verdict(role, prompt, schema) if callable(verdict) else verdict
    return _spawn


def disposition(fid: str, disp: str = "accepted",
                rationale: Optional[str] = None) -> dict:
    d: dict = {"finding_id": fid, "disposition": disp}
    if rationale is not None:
        d["rationale"] = rationale
    elif disp == "rejected":
        d["rationale"] = f"rejected {fid}: by design (test rationale)"
    return d


def triage_verdict(round_n: int, dispositions: list,
                   commit_ref: Optional[str],
                   summary: str = "triaged") -> dict:
    return {
        "schema": "flow-triage-verdict@1",
        "round": round_n,
        "dispositions": list(dispositions),
        "commit_ref": commit_ref,
        "summary": summary,
    }


def committing_triage(repo: str, round_n: int, dispositions: list, *,
                      files: Optional[dict] = None,
                      msg: Optional[str] = None,
                      leave_dirty: Optional[dict] = None):
    """A CALLABLE canned triage response: commits ``files`` as the fix commit
    (staging ONLY those paths — the prompt's discipline: QA's uncommitted
    allowlisted artifacts are never folded in) and cites its REAL sha. With
    no accepted disposition pass files=None — the verdict then carries
    commit_ref null and nothing changes."""
    def _spawn(role: str, prompt: str, schema: dict) -> dict:
        sha: Optional[str] = None
        if files:
            for rel, content in files.items():
                full = os.path.join(repo, rel)
                os.makedirs(os.path.dirname(full) or repo, exist_ok=True)
                with open(full, "w", encoding="utf-8") as fh:
                    fh.write(content)
            git(repo, "add", "--", *files.keys())
            git(repo, "commit", "-q", "-m",
                msg or f"fix(scope): close qa R{round_n} findings")
            sha = git(repo, "rev-parse", "HEAD").strip()
        for rel, content in (leave_dirty or {}).items():
            full = os.path.join(repo, rel)
            os.makedirs(os.path.dirname(full) or repo, exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write(content)
        return triage_verdict(round_n, dispositions, sha)
    return _spawn


def write_requirement(root: str) -> str:
    path = os.path.join(root, "requirement.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# Requirement\n\nShip the thing.\n")
    return path


def write_decision(path: str, flow_id: str, halt: dict, kind: str, *,
                   action_fields: Optional[dict] = None,
                   checkpoint_id: Optional[str] = None,
                   checkpoint_digest: Optional[str] = None,
                   note: Optional[str] = None,
                   signed_at: str = "2026-07-30T09:00:00Z") -> dict:
    """Author a schema-valid flow-checkpoint-decision file bound to the live
    pause (or to explicit override targets, for the stale/mismatch tests)."""
    action: dict = {"kind": kind}
    if kind in ("abort", "re_scope", "no_ship"):
        action.setdefault("rationale", "test rationale")
    action.update(action_fields or {})
    decision = {
        "schema": "flow-checkpoint-decision@1",
        "flow_id": flow_id,
        "checkpoint_id": checkpoint_id or halt["checkpoint_id"],
        "checkpoint_digest": checkpoint_digest or halt["checkpoint_digest"],
        "action": action,
        "signer": "flow-test-human",
        "signed_at": signed_at,
    }
    if note is not None:
        decision["note"] = note
    decision["decision_digest"] = compute_decision_digest(decision)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(decision, fh, indent=2, sort_keys=True)
    return decision


def read_state_json(run_dir: str) -> dict:
    with open(os.path.join(run_dir, "state.json"), "r", encoding="utf-8") as fh:
        return json.load(fh)
