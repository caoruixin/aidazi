"""engine-kit/flow — the flow-mode orchestration engine (flow-orchestration
PLAN §4.1): a small deterministic state machine driving the 4-agent chain
plan → plan-review → HUMAN plan signoff → deliver → qa/triage loop → HUMAN
ship signoff. Independent of the legacy delivery engine (driver/campaign are
never imported); pure components (adapters, audit_log, effective_role_config)
are reused."""

from .state import (  # noqa: F401
    FlowHardFail,
    FlowState,
    InFlightOp,
    WorkspaceFingerprint,
    workspace_fingerprint,
)
from .engine import (  # noqa: F401
    EXIT_DONE,
    EXIT_ENDED,
    EXIT_ERROR,
    EXIT_INVALID,
    EXIT_PAUSED,
    FlowEngine,
)
from .cli import build_flow_adapters, main  # noqa: F401

__all__ = [
    "FlowEngine",
    "FlowState",
    "FlowHardFail",
    "InFlightOp",
    "WorkspaceFingerprint",
    "workspace_fingerprint",
    "build_flow_adapters",
    "main",
    "EXIT_DONE",
    "EXIT_ERROR",
    "EXIT_INVALID",
    "EXIT_PAUSED",
    "EXIT_ENDED",
]
