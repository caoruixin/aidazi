#!/usr/bin/env python3
"""flow.cli — argparse entry for the flow engine (flow-orchestration PLAN §4.1).

Exit-code contract: 0 DONE / 1 ERROR / 2 INVALID / 10 PAUSED / 11 ENDED.

Fail-closed front door: the charter MUST declare ``orchestration_mode: flow``
AND pass the charter_validator's flow validation before an engine is even
constructed (mirror of run_loop's --allow-real enforcement posture, but
unconditional — flow has no lenient mock bypass).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Optional

try:
    import yaml
except ImportError:  # pragma: no cover - import guard
    sys.stderr.write("flow.cli: PyYAML is required (pip install pyyaml)\n")
    raise

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
_VALIDATORS_DIR = os.path.join(_ENGINE_KIT_DIR, "validators")
for _p in (_ENGINE_KIT_DIR, _VALIDATORS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from adapters import MockAdapter, resolve_adapter_class  # noqa: E402

try:
    from .engine import (  # noqa: E402
        EXIT_DONE, EXIT_ENDED, EXIT_ERROR, EXIT_INVALID, EXIT_PAUSED,
        FlowEngine)
    from .state import FlowHardFail  # noqa: E402
    from . import deliver as flow_deliver  # noqa: E402
    from . import plan_loop as flow_plan_loop  # noqa: E402
    from . import qa_loop as flow_qa_loop  # noqa: E402
    from . import signoff as flow_signoff  # noqa: E402
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    from engine import (  # noqa: E402
        EXIT_DONE, EXIT_ENDED, EXIT_ERROR, EXIT_INVALID, EXIT_PAUSED,
        FlowEngine)
    from state import FlowHardFail  # noqa: E402
    import deliver as flow_deliver  # noqa: E402
    import plan_loop as flow_plan_loop  # noqa: E402
    import qa_loop as flow_qa_loop  # noqa: E402
    import signoff as flow_signoff  # noqa: E402

#: The four charter-routed flow roles (triage rides the deliver adapter).
FLOW_ADAPTER_ROLES: tuple[str, ...] = ("plan", "plan_review", "deliver", "qa")


def _default_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _slug(s: Any) -> str:
    out = re.sub(r"[^A-Za-z0-9._-]", "-", str(s)).strip("-.").lower()
    return out or "flow"


def default_flow_id(charter: dict, now: Callable[[], str]) -> str:
    """``<mission-slug>-<yyyymmdd-hhmmss>`` from the INJECTABLE clock (tests
    pass a deterministic one — never a direct wall-clock read here)."""
    mission = (charter.get("mission") or {}) if isinstance(charter, dict) else {}
    slug = _slug(mission.get("id") or "flow")[:64]
    ts = re.sub(r"[^0-9T]", "", now()).replace("T", "-")[:15]
    return f"{slug}-{ts}"


def build_flow_adapters(charter: dict, *, allow_real: bool = False,
                        canned: Optional[dict] = None) -> dict[str, Any]:
    """One adapter per flow role from the charter's tooling routing.

    DEFAULT (``allow_real=False``): a MockAdapter per role sharing ONE canned
    replay table keyed ``(role, call_index)`` / ``(role,)`` (multi-round tests;
    triage spawns key as ``("triage", i)`` on the deliver adapter). No canned
    table ⇒ any spawn raises AdapterError — fail-closed, never a fabricated
    verdict. ``allow_real=True`` resolves each role's harness through
    ADAPTER_REGISTRY (run_loop.build_adapters pattern, condensed); real
    adapters still refuse I/O unless AIDAZI_ALLOW_REAL_ADAPTER=1 (their own
    gate), so building them is safe."""
    tooling = charter.get("tooling") or {}
    adapters: dict[str, Any] = {}
    for role in FLOW_ADAPTER_ROLES:
        rc = tooling.get(role) or {}
        harness = str(rc.get("harness") or rc.get("agent_kind") or "")
        provider = str(rc.get("provider") or "")
        model = str(rc.get("model") or "")
        if allow_real:
            cls = resolve_adapter_class(harness or "mock", role=role)
            base_url = rc.get("endpoint", "")
            if not base_url and rc.get("endpoint_env"):
                base_url = os.environ.get(rc["endpoint_env"], "")
            kwargs: dict[str, Any] = dict(
                provider=provider, model=model, base_url=base_url,
                api_key_env=rc.get("api_key_env", ""))
            if rc.get("reasoning_effort"):
                kwargs["reasoning_effort"] = str(rc["reasoning_effort"])
            if "timeout_seconds" in rc:
                ts = rc["timeout_seconds"]
                if isinstance(ts, bool) or not isinstance(ts, int) or ts < 1:
                    raise ValueError(
                        f"charter tooling.{role}.timeout_seconds must be a "
                        f"positive integer (seconds); got {ts!r}")
                kwargs["timeout_seconds"] = ts
            adapters[role] = cls(**kwargs)
        else:
            adapters[role] = MockAdapter(
                dict(canned or {}),
                harness=harness or "mock",
                provider=provider or "mock",
                model=model or "mock-model",
            )
    return adapters


def _validate_flow_charter(charter: Any) -> Optional[str]:
    """Run the charter_validator's flow validation — FAIL-CLOSED: an
    unavailable validator refuses (returns a reason) rather than skipping."""
    try:
        import charter_validator as cv  # noqa: E402  (engine-kit/validators)
    except Exception as exc:  # noqa: BLE001 - refusal, not a crash
        return f"charter_validator unavailable ({exc}) — refusing (fail-closed)"
    try:
        report = cv.validate_charter(charter)
    except Exception as exc:  # noqa: BLE001 - schema load failures etc.
        return f"charter validation could not run ({exc}) — refusing"
    if not report.ok:
        return report.render()
    return None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="flow_run",
        description="aidazi flow-mode engine (plan → plan-review → human sign "
                    "→ deliver → qa loop → human ship). Exit codes: 0 done / "
                    "1 error / 2 invalid / 10 paused / 11 ended.")
    p.add_argument("--charter", required=True,
                   help="path to the flow mission charter YAML "
                        "(orchestration_mode: flow)")
    p.add_argument("--repo-dir", required=True,
                   help="the adopter git repo the flow operates on")
    p.add_argument("--requirement", default=None,
                   help="requirement document for a FRESH start (snapshotted "
                        "into the run home)")
    p.add_argument("--flow-id", default=None,
                   help="flow id (default: <mission-slug>-<timestamp>); "
                        "REQUIRED (or --run-dir) for --resume/--decision")
    p.add_argument("--resume", action="store_true",
                   help="resume an existing flow from its state.json")
    p.add_argument("--decision", default=None, metavar="FILE",
                   help="ingest a flow-checkpoint-decision file (three-phase "
                        "journal), then continue driving")
    p.add_argument("--allow-real", action="store_true",
                   help="build REAL adapters from the charter harnesses "
                        "(default: mock; real I/O additionally needs "
                        "AIDAZI_ALLOW_REAL_ADAPTER=1)")
    p.add_argument("--run-dir", default=None,
                   help="override the run home (default: "
                        "<repo>/.orchestrator/flow/<flow_id>/)")
    p.add_argument("--sign-plan", action="store_true",
                   help="human plan signoff: compute + stamp the "
                        "flow-plan-signoff document for the flow at its "
                        "plan_signoff gate, then exit (resume separately). "
                        "Refused when the flow is not at plan signoff or the "
                        "plan review has not PASSed")
    p.add_argument("--signer", default=None,
                   help="signer identity recorded on --sign-plan/--sign-ship "
                        "(default: $USER, else 'human')")
    p.add_argument("--sign-ship", action="store_true",
                   help="human ship signoff: author the ship-variant "
                        "flow-checkpoint-decision from LIVE state (all five "
                        "bindings) and ingest it — or, with --decision FILE, "
                        "validate + ingest a provided ship decision. Refused "
                        "when the flow is not paused at flow_ship_signoff")
    return p


def main(argv: Optional[list[str]] = None, *,
         now: Optional[Callable[[], str]] = None) -> int:
    args = build_parser().parse_args(argv)
    now = now or _default_now

    try:
        with open(args.charter, "r", encoding="utf-8") as fh:
            charter = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as exc:
        print(f"flow: cannot load charter {args.charter!r}: {exc}")
        return EXIT_INVALID
    if not isinstance(charter, dict):
        print("flow: charter must be a YAML mapping")
        return EXIT_INVALID
    if charter.get("orchestration_mode") != "flow":
        print(f"flow: charter orchestration_mode="
              f"{charter.get('orchestration_mode')!r} — the flow engine drives "
              f"ONLY 'orchestration_mode: flow' charters (legacy/absent modes "
              f"belong to run_loop/campaign)")
        return EXIT_INVALID
    validation_problem = _validate_flow_charter(charter)
    if validation_problem is not None:
        print("flow: charter failed validation —")
        print(validation_problem)
        return EXIT_INVALID

    resuming = bool(args.resume or args.decision)
    if args.sign_plan and args.sign_ship:
        print("flow: --sign-plan and --sign-ship are two different discrete "
              "signing acts — one per invocation")
        return EXIT_INVALID
    if args.sign_plan and (resuming or args.requirement):
        print("flow: --sign-plan is a discrete signing act on an EXISTING "
              "paused flow; it cannot combine with --resume/--decision/"
              "--requirement (sign first, then --resume separately)")
        return EXIT_INVALID
    if args.sign_ship and (args.resume or args.requirement):
        print("flow: --sign-ship is a discrete signing act on an EXISTING "
              "flow paused at flow_ship_signoff; it cannot combine with "
              "--resume/--requirement (--decision FILE is allowed: a "
              "provided ship decision is validated + ingested)")
        return EXIT_INVALID
    if resuming and args.requirement:
        print("flow: --requirement is a FRESH-start input; it cannot combine "
              "with --resume/--decision (the snapshot in the run home is the "
              "authority)")
        return EXIT_INVALID
    if not resuming and not args.sign_plan and not args.sign_ship \
            and not args.requirement:
        print("flow: a fresh start requires --requirement <file>")
        return EXIT_INVALID
    if (resuming or args.sign_plan or args.sign_ship) \
            and not (args.flow_id or args.run_dir):
        print("flow: --resume/--decision/--sign-plan/--sign-ship needs "
              "--flow-id (or --run-dir) to locate the existing run home (a "
              "derived default id would point at a NEW empty run)")
        return EXIT_INVALID

    flow_id = args.flow_id or default_flow_id(charter, now)
    try:
        adapters = build_flow_adapters(charter, allow_real=args.allow_real)
        engine = FlowEngine(
            charter, args.repo_dir,
            adapters=adapters,
            flow_id=flow_id,
            run_dir=args.run_dir,
            requirement_path=args.requirement,
            allow_real=args.allow_real,
        )
        flow_plan_loop.wire(engine)  # Cluster B: plan loop + signoff surface
        flow_deliver.wire(engine)    # Cluster C: deliver step + retry applier
        flow_qa_loop.wire(engine)    # Cluster D: qa loop + triage + ship
    except (FlowHardFail, ValueError, OSError) as exc:
        print(f"flow: cannot construct engine — {exc}")
        return EXIT_INVALID

    if args.sign_ship:
        signer = args.signer or os.environ.get("USER") or "human"
        try:
            if args.decision:
                engine.ingest_decision(args.decision)
            else:
                decision, path = flow_qa_loop.sign_ship(engine, signer=signer)
                print(f"flow: ship decision authored by {signer!r}: {path}")
                engine.ingest_decision(path)
            rc = engine.run(resume=True)
        except FlowHardFail as exc:
            print(f"flow: --sign-ship REFUSED — {exc.reason}")
            return EXIT_INVALID
        if rc == EXIT_DONE:
            print("flow: DONE — shipped.")
        elif rc == EXIT_ENDED:
            print(f"flow: ENDED by human decision. rc={EXIT_ENDED}")
        return rc

    if args.sign_plan:
        signer = args.signer or os.environ.get("USER") or "human"
        try:
            digest, path = flow_signoff.sign_plan(engine, signer=signer)
        except FlowHardFail as exc:
            print(f"flow: --sign-plan REFUSED — {exc.reason}")
            return EXIT_INVALID
        print(f"flow: plan SIGNED by {signer!r}")
        print(f"flow: signed_scope_hash {digest}")
        print(f"flow: signoff written: {path}")
        print("flow: next: --resume (the resume path re-verifies signoff "
              "freshness, then unlocks deliver)")
        return EXIT_DONE

    try:
        if args.decision:
            engine.ingest_decision(args.decision)
            rc = engine.run(resume=True)
        else:
            rc = engine.run(resume=args.resume)
    except FlowHardFail as exc:
        print(f"flow: HARD FAIL — {exc.reason}")
        if exc.checkpoint_path:
            print(f"flow: checkpoint written: {exc.checkpoint_path}")
        return EXIT_ERROR
    if rc == EXIT_PAUSED:
        halt = engine.state.halt if engine.state else None
        cid = (halt or {}).get("checkpoint_id", "?")
        print(f"flow: PAUSED at checkpoint {cid!r} — resolve it "
              f"(--decision <file>), then --resume. rc={EXIT_PAUSED}")
    elif rc == EXIT_ENDED:
        print(f"flow: ENDED by human decision. rc={EXIT_ENDED}")
    elif rc == EXIT_DONE:
        print("flow: DONE — shipped.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
