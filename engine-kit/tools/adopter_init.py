#!/usr/bin/env python3
"""adopter_init.py — one-command new-adopter bootstrap (Phase-5, design §4).

Scaffolds a fresh aidazi adopter (from an answers file OR interactive prompts) and exits with
the four adoption validators GREEN (or a printed remediation list). Cluster 2 = the offline
scaffolding CORE; Cluster 3 adds the interactive layer + the env-gated Facet-A reachability
probe.

Architecture (design §2 invariants):
  * I1  pure core / IO shell — ``build_artifacts(plan, templates)`` is a PURE function (no
        filesystem writes, no network, no reads: it operates on PRE-LOADED template strings +
        the plan). ``load_templates`` does the reads; ``materialize`` does the writes.
  * I2  guarded dest — ``assert_writable_dest`` refuses (exit 3) a dest that IS the framework
        repo OR is nested inside ``framework_root``; it runs BEFORE any write. The framework
        tree is mounted under ``<dest>/aidazi/`` (NOT the dest root) so ``is_framework_repo``
        does not flag the adopter.
  * I3  never auto-confirm — the tool NEVER emits ``confirmed_by_human: true`` on its own; the
        intent-contract confirm flag and the seed brief's gate-1 token come ONLY from the
        answers (the human). A false/absent flag ⇒ a truthful ``partial`` signed-brief.
  * I4  offline gate — the hard exit gate is the four offline/deterministic validators; the
        live reachability probe (Cluster 3) is env-gated and advisory.

CLI:
  python engine-kit/tools/adopter_init.py <dest> [--answers answers.json]
    [--framework-root PATH] [--force] [--overwrite] [--dry-run]
    [--probe off|binary|live] [--emit-answers PATH]
  Omit --answers for interactive prompts. --probe live is env-gated by
  AIDAZI_ADOPTER_INIT_LIVE_PROBE=1 (the only tier that makes a network call).

Orchestration mode: answers may carry ``orchestration_mode: "flow"`` (interactive: the mode
question, default delivery) to scaffold a FLOW-mode adopter — the 4-role chain charter built
from ``templates/flow/mission-charter.flow.yaml`` (author binds tooling.plan+deliver, judge
binds tooling.plan_review+qa; independence + writer tool grants preflighted fail-closed at
answer time). Absent/``delivery`` keeps today's 5-role scaffold byte-identical.

Brownfield contract (design §6.2): the tool is a BOOTSTRAP, not a migrator. On a non-empty dest
(``--force``) it CREATES only the files that are absent and PRESERVES every existing adopter file
byte-for-byte. It never rewrites governed/wiring/human content that is already present; if a kept
file is incompatible with adoption the exit validators report it (exit 2, remediation printed)
rather than the tool silently overwriting it. ``--overwrite`` is the explicit human escape hatch
to regenerate the tool-authored artifacts.

Two files are, by design, NOT adopter-authored source and so are exempt from byte-for-byte
preservation: (1) ``.gitignore`` — required patterns are ALWAYS append-merged (existing lines
kept, never clobbered — even under ``--overwrite`` — because dropping an adopter's ignore patterns
is a footgun); (2) ``docs/current/adoption-readiness.md`` — a TOOL-OWNED status snapshot the exit
validators regenerate every run so it reflects the current adoption check (a stale snapshot would
misreport status); it is not hand-authored content.

Exit codes: 0 all four validators green; 2 validation failed (remediation printed);
3 refused (dest is/inside the framework repo, non-empty dest without --force, or invalid
answers).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from typing import Optional

import yaml

# --- framework wiring: import the four validators as libraries (I7: no runtime coupling) --- #
_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
_FRAMEWORK_ROOT_DEFAULT = os.path.dirname(os.path.dirname(_TOOLS_DIR))  # <root>/engine-kit/tools -> <root>
_VALIDATORS_DIR = os.path.join(_FRAMEWORK_ROOT_DEFAULT, "engine-kit", "validators")
if _VALIDATORS_DIR not in sys.path:
    sys.path.insert(0, _VALIDATORS_DIR)

import adoption_status  # noqa: E402
import adopter_wiring_validator  # noqa: E402
import charter_validator  # noqa: E402
import control_plane_validator  # noqa: E402

FRAMEWORK_VERSION = "v4.0.0"
# Framework subtrees mounted under <dest>/aidazi/ (design §4.3). engine-kit gives
# _engine_kit_present its aidazi/engine-kit/orchestrator/driver.py; the rest resolve the
# governance/process/role-card/schema references in the emitted AGENTS.md.
FRAMEWORK_MOUNT_DIRS = ("engine-kit", "governance", "process", "role-cards", "schemas",
                        "templates", "skills")
_COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".gate", ".git")


class InitError(Exception):
    """A refusal / precondition failure (maps to exit 3)."""


# --------------------------------------------------------------------------- #
# AdopterPlan — the fully-resolved answers (design §4.2 / schema §7.1)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LLMRole:
    harness: str
    provider: str
    model: str
    capability_ref: Optional[str] = None
    endpoint: Optional[str] = None
    endpoint_env: Optional[str] = None
    api_key_env: Optional[str] = None


@dataclass(frozen=True)
class AdopterPlan:
    adopter_name: str
    track: str
    greenfield: bool
    mission_id: str
    intent_goal: str
    intent_standard: str
    intent_proof: str
    intent_confirmed: bool
    intent_confirmed_at: Optional[str]
    autonomy_level: str
    # Legacy (delivery) fields — None on a flow plan; delivery construction unchanged.
    subsprint_sequence: Optional[list]
    layers_allowed: Optional[list]
    modules_in_scope: Optional[list]
    explicitly_out_of_scope: Optional[list]
    budget: dict
    llm_roles: Optional[dict]  # role -> LLMRole (delivery); None on a flow plan
    eval_cmd: str
    eval_timeout: int
    brief_title: str
    brief_summary: str
    brief_confirmed: bool
    brief_customer_signed: bool
    # Flow-mode fields (orchestration_mode == "flow"); None/defaults on a delivery plan.
    orchestration_mode: str = "delivery"
    flow_author: Optional[LLMRole] = None       # binds tooling.plan AND tooling.deliver
    flow_judge: Optional[LLMRole] = None        # binds tooling.plan_review AND tooling.qa
    qa_write_allowlist: Optional[list] = None
    qa_do_not_touch: Optional[list] = None
    deliver_tools: Optional[list] = None        # resolved (default applied) at plan build
    qa_tools: Optional[list] = None             # resolved; None = pop tooling.qa.tools
    raw: dict = field(default_factory=dict, repr=False)


def _answers_schema_path(framework_root: str) -> str:
    return os.path.join(framework_root, "schemas", "adopter-init-answers.schema.json")


def load_answers(path: str, framework_root: str) -> AdopterPlan:
    """Parse + schema-validate the answers JSON, returning an AdopterPlan (raises InitError).

    FLOW answers additionally run the full flow preflight here (in-memory charter validation
    + the writer tool-grant check) so a doomed flow scaffold is REFUSED (exit 3) BEFORE any
    write — the wizard's rejection text IS the validator's error text. Delivery answers keep
    today's exact semantics (schema check only; charter problems surface at the exit gate as
    rc 2) — [Codex R1-6]."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise InitError(f"could not read answers file {path!r}: {exc}")

    _validate_answers_schema(data, framework_root)
    if data.get("orchestration_mode") == "flow":
        errs = _capability_preflight(data, framework_root)
        if errs:
            raise InitError("flow answers failed preflight:\n  - " + "\n  - ".join(errs))
    return _plan_from_data(data)


def _plan_from_data(data: dict) -> AdopterPlan:
    """Construct an AdopterPlan from ALREADY-VALIDATED answers data (shared by the --answers
    and interactive paths). Mode-dispatched: a `flow` answers dict builds a flow plan; the
    delivery construction below is UNCHANGED."""
    if data.get("orchestration_mode") == "flow":
        return _plan_from_data_flow(data)
    ic = data["intent_contract"]
    scope = data["autonomy"]["approved_scope"]
    roles = {
        name: LLMRole(
            harness=r["harness"], provider=r["provider"], model=r["model"],
            capability_ref=r.get("capability_ref"), endpoint=r.get("endpoint"),
            endpoint_env=r.get("endpoint_env"), api_key_env=r.get("api_key_env"),
        )
        for name, r in data["llm_roles"].items()
    }
    brief = data.get("research_brief") or {}
    return AdopterPlan(
        adopter_name=data["adopter_name"],
        track=data["track"],
        greenfield=data.get("greenfield", True),
        mission_id=data.get("mission_id") or "M1",
        intent_goal=ic["goal"], intent_standard=ic["standard"], intent_proof=ic["proof_of_done"],
        intent_confirmed=bool(ic.get("confirmed_by_human", False)),
        intent_confirmed_at=ic.get("confirmed_at"),
        autonomy_level=data["autonomy"]["level"],
        subsprint_sequence=list(scope["subsprint_sequence"]),
        layers_allowed=list(scope["layers_allowed"]),
        modules_in_scope=list(scope["modules_in_scope"]),
        explicitly_out_of_scope=list(scope.get("explicitly_out_of_scope", [])),
        budget=dict(data["autonomy"]["budget"]),
        llm_roles=roles,
        eval_cmd=data["eval"]["cmd"], eval_timeout=int(data["eval"]["timeout_seconds"]),
        brief_title=brief.get("title") or f"{data['adopter_name']} seed brief",
        brief_summary=brief.get("summary") or ic["goal"],
        brief_confirmed=bool(brief.get("confirmed_by_human", False)),
        brief_customer_signed=bool(brief.get("customer_signed", False)),
        raw=data,
    )


#: tooling.deliver.tools default (and tooling.qa.tools when the judge harness is claude_code):
#: the flow template's writer grant — Bash included because a headless claude_code session
#: auto-denies Bash without an explicit grant (the flow engine refuses such a spawn).
_FLOW_WRITER_TOOLS_DEFAULT: tuple = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")


def _plan_from_data_flow(data: dict) -> AdopterPlan:
    """Construct a FLOW AdopterPlan from ALREADY-VALIDATED flow answers. Tool grants are
    resolved HERE (default applied) so both the answer-time preflight and the charter build
    see the same effective lists; qa_tools stays None (⇒ pop) for a non-claude_code judge."""
    ic = data["intent_contract"]
    flow = data["flow"]

    def _role(r: dict) -> LLMRole:
        return LLMRole(
            harness=r["harness"], provider=r["provider"], model=r["model"],
            capability_ref=r.get("capability_ref"), endpoint=r.get("endpoint"),
            endpoint_env=r.get("endpoint_env"), api_key_env=r.get("api_key_env"),
        )

    author, judge = _role(flow["author"]), _role(flow["judge"])
    qa_tools = flow.get("qa_tools")
    if qa_tools:
        qa_tools = list(qa_tools)
    elif judge.harness == "claude_code":
        qa_tools = list(_FLOW_WRITER_TOOLS_DEFAULT)
    else:
        qa_tools = None
    brief = data.get("research_brief") or {}
    return AdopterPlan(
        adopter_name=data["adopter_name"],
        track=data["track"],
        greenfield=data.get("greenfield", True),
        mission_id=data.get("mission_id") or "M1",
        intent_goal=ic["goal"], intent_standard=ic["standard"], intent_proof=ic["proof_of_done"],
        intent_confirmed=bool(ic.get("confirmed_by_human", False)),
        intent_confirmed_at=ic.get("confirmed_at"),
        autonomy_level=flow.get("autonomy_level") or "human_in_the_loop",
        subsprint_sequence=None, layers_allowed=None, modules_in_scope=None,
        explicitly_out_of_scope=None,
        budget=dict(flow["budget"]),
        llm_roles=None,
        eval_cmd=data["eval"]["cmd"], eval_timeout=int(data["eval"]["timeout_seconds"]),
        brief_title=brief.get("title") or f"{data['adopter_name']} seed brief",
        brief_summary=brief.get("summary") or ic["goal"],
        brief_confirmed=bool(brief.get("confirmed_by_human", False)),
        brief_customer_signed=bool(brief.get("customer_signed", False)),
        orchestration_mode="flow",
        flow_author=author, flow_judge=judge,
        qa_write_allowlist=list(flow["qa"]["write_allowlist"]),
        qa_do_not_touch=list(flow["qa"]["do_not_touch"]),
        deliver_tools=list(flow.get("deliver_tools") or _FLOW_WRITER_TOOLS_DEFAULT),
        qa_tools=qa_tools,
        raw=data,
    )


def _validate_answers_schema(data: dict, framework_root: str) -> None:
    """Validate answers against schemas/adopter-init-answers.schema.json (fail-closed)."""
    schema_path = _answers_schema_path(framework_root)
    try:
        with open(schema_path, "r", encoding="utf-8") as fh:
            schema = json.load(fh)
    except OSError as exc:
        raise InitError(f"answers schema unavailable at {schema_path!r}: {exc}")
    try:
        import jsonschema  # type: ignore
    except ImportError:
        # jsonschema is the validators' own dependency; if absent, do a minimal required-key
        # check so we still fail closed on obviously-wrong answers.
        _minimal_answers_check(data)
        return
    try:
        jsonschema.validate(data, schema)
    except jsonschema.ValidationError as exc:  # type: ignore[attr-defined]
        raise InitError(f"answers do not satisfy adopter-init-answers.schema.json: {exc.message}")


def _minimal_answers_check(data: dict) -> None:
    """No-jsonschema fallback — MODE-AWARE so it fails closed on flow answers too (the
    mode split's fail-closed shapes must not depend on the optional jsonschema dep)."""
    if data.get("orchestration_mode") == "flow":
        for key in ("adopter_name", "track", "intent_contract", "flow", "eval"):
            if key not in data:
                raise InitError(f"answers missing required key: {key!r}")
        for key in ("llm_roles", "autonomy"):
            if key in data:
                raise InitError(f"flow answers must not carry legacy key {key!r}")
        flow = data.get("flow") or {}
        for role in ("author", "judge"):
            r = flow.get(role)
            if not isinstance(r, dict) or not all(k in r for k in ("harness", "provider", "model")):
                raise InitError(f"flow.{role} must have harness/provider/model")
            if r["harness"] == "headless" and not (r.get("api_key_env")
                                                   and (r.get("endpoint") or r.get("endpoint_env"))):
                raise InitError(f"headless flow.{role} requires api_key_env + endpoint/endpoint_env")
        qa = flow.get("qa")
        if not isinstance(qa, dict):
            raise InitError("flow.qa must be an object with write_allowlist + do_not_touch")
        for key in ("write_allowlist", "do_not_touch"):
            if not isinstance(qa.get(key), list) or not qa.get(key):
                raise InitError(f"flow.qa.{key} must be a non-empty array of globs")
        if not isinstance(flow.get("budget"), dict):
            raise InitError("flow.budget is required")
        return
    if "flow" in data:
        # The required-key discriminator idiom: a legacy-shaped file carrying `flow` without
        # orchestration_mode: "flow" is REFUSED — never a silent delivery scaffold.
        raise InitError("answers carry a 'flow' object without orchestration_mode: 'flow'; "
                        "refused (a mode-less file never scaffolds silently as delivery)")
    for key in ("adopter_name", "track", "intent_contract", "autonomy", "llm_roles", "eval"):
        if key not in data:
            raise InitError(f"answers missing required key: {key!r}")
    for role in ("research", "deliver", "dev", "review", "acceptance"):
        r = (data.get("llm_roles") or {}).get(role)
        if not isinstance(r, dict) or not all(k in r for k in ("harness", "provider", "model")):
            raise InitError(f"llm_roles.{role} must have harness/provider/model")
        if r["harness"] == "headless" and not (r.get("api_key_env") and (r.get("endpoint") or r.get("endpoint_env"))):
            raise InitError(f"headless role {role} requires api_key_env + endpoint/endpoint_env")


# --------------------------------------------------------------------------- #
# load_templates — the only reads for build_artifacts (keeps build_artifacts pure)
# --------------------------------------------------------------------------- #
def load_templates(framework_root: str) -> dict:
    """Read the framework template files build_artifacts fills. Pure inputs thereafter.
    BOTH mode templates are loaded regardless of mode so build_artifacts' signature and
    purity are unchanged."""
    def _read(rel: str) -> str:
        with open(os.path.join(framework_root, rel), "r", encoding="utf-8") as fh:
            return fh.read()

    return {"charter": _read(os.path.join("templates", "mission-charter.yaml")),
            "flow_charter": _read(os.path.join("templates", "flow",
                                               "mission-charter.flow.yaml"))}


# --------------------------------------------------------------------------- #
# build_artifacts — PURE (design §4.3). No I/O, no network. (plan, templates) -> {relpath: text}
# --------------------------------------------------------------------------- #
def build_artifacts(plan: AdopterPlan, templates: dict, probe_rows: Optional[list] = None) -> dict:
    flow = plan.orchestration_mode == "flow"
    artifacts: dict = {}
    if flow:
        artifacts["charter.yaml"] = _build_flow_charter(plan, templates["flow_charter"])
        artifacts["AGENTS.md"] = _build_agents_md_flow(plan)
    else:
        artifacts["charter.yaml"] = _build_charter(plan, templates["charter"])
        artifacts["AGENTS.md"] = _build_agents_md(plan)

    harnesses = _plan_harnesses(plan)
    if "claude_code" in harnesses:
        artifacts["CLAUDE.md"] = "@AGENTS.md\n"
    if "cursor" in harnesses:
        artifacts[os.path.join(".cursor", "rules", "00-aidazi-governance.mdc")] = _CURSOR_RULE

    artifacts["docs/current/adoption-state.md"] = _build_adoption_state(plan)
    artifacts["docs/current/onboarding-record.md"] = _build_onboarding_record(plan, probe_rows)
    artifacts["docs/current/adoption-config.md"] = _build_adoption_config(plan)
    artifacts["docs/current/implementation-stack.md"] = _doc_stub(
        plan, "Implementation stack",
        "Adopter product/runtime stack snapshot (Step 4a). Fill with the concrete stack; this "
        "is distinct from the agent execution stack in charter.yaml `tooling`.")
    artifacts["docs/current/runtime_invariants.md"] = _doc_stub(
        plan, "Runtime invariants", "Load-bearing invariants the delivery loop must preserve.")
    artifacts["docs/current/domain_taxonomy.md"] = _doc_stub(
        plan, "Domain taxonomy", "The adopter's domain vocabulary and entity taxonomy.")
    artifacts["docs/current/agent_context_guide.md"] = _build_agent_context_guide(plan)

    brief_name = f"RB-001-{_slug(plan.adopter_name)}.md"
    artifacts[os.path.join("docs", "research-briefs", brief_name)] = _build_seed_brief(plan)

    if not flow:
        # The requirements ledger is a campaign/roadmap-class LEGACY artifact; flow's sole
        # scope authority is the human-signed PLAN.md, so a flow adopter gets no ledger.
        artifacts["docs/requirements-ledger.json"] = _build_requirements_ledger(plan)
    artifacts[".gitignore"] = _GITIGNORE
    # keep the runtime control/audit dirs in the tree
    artifacts[os.path.join(".orchestrator", "control", ".gitkeep")] = ""
    artifacts[os.path.join(".orchestrator", "audit", ".gitkeep")] = ""
    return artifacts


# ---- charter (parse template -> mutate -> dump; fill-in-place, preserve required blocks) ---- #
def _build_charter(plan: AdopterPlan, template_text: str) -> str:
    charter = yaml.safe_load(template_text)
    charter["mission"]["id"] = plan.mission_id
    charter["mission"]["goal"] = plan.intent_goal

    scope = charter["autonomy"]["approved_scope"]
    scope["subsprint_sequence"] = list(plan.subsprint_sequence)
    scope["layers_allowed"] = list(plan.layers_allowed)
    scope["modules_in_scope"] = list(plan.modules_in_scope)
    if plan.explicitly_out_of_scope:
        scope["explicitly_out_of_scope"] = list(plan.explicitly_out_of_scope)
    else:
        scope.pop("explicitly_out_of_scope", None)
    charter["autonomy"]["level"] = plan.autonomy_level

    charter["budget"]["max_fix_rounds_total"] = plan.budget["max_fix_rounds_total"]
    charter["budget"]["max_wall_clock_minutes"] = plan.budget["max_wall_clock_minutes"]
    if "max_api_usd" in plan.budget:
        charter["budget"]["max_api_usd"] = plan.budget["max_api_usd"]

    for role, binding in plan.llm_roles.items():
        cfg = charter["tooling"][role]
        cfg["agent_kind"] = binding.harness  # legacy-required field mirrors harness
        cfg["harness"] = binding.harness
        cfg["provider"] = binding.provider
        cfg["model"] = binding.model
        # [C2 B-2] set-or-POP capability_ref so a role whose harness/binding changed can NEVER
        # inherit a stale template ref (which would trip the capability gate on answers that did
        # not name it). Without a ref the gate resolves by (provider, model) instead.
        if binding.capability_ref:
            cfg["capability_ref"] = binding.capability_ref
        else:
            cfg.pop("capability_ref", None)
        # headless routing (NAMES only; values live in the adopter's .env.local)
        for key, val in (("endpoint", binding.endpoint), ("endpoint_env", binding.endpoint_env),
                         ("api_key_env", binding.api_key_env)):
            if val:
                cfg[key] = val
            else:
                cfg.pop(key, None)

    charter["tooling"]["eval"]["cmd"] = plan.eval_cmd
    charter["tooling"]["eval"]["timeout_seconds"] = plan.eval_timeout

    # intent_contract (I3: confirmed flag from plan only; the engine never auto-confirms).
    charter["intent_contract"] = {
        "goal": plan.intent_goal,
        "standard": plan.intent_standard,
        "proof_of_done": plan.intent_proof,
        "confirmed_by_human": plan.intent_confirmed,
        "confirmed_at": plan.intent_confirmed_at,
    }

    header = (
        f"# Mission charter for {plan.adopter_name} — generated by adopter_init.py\n"
        f"# Schema: aidazi/schemas/mission-charter.schema.json. Fill/tune values as the project\n"
        f"# evolves; the 9 MANDATORY_CHECKPOINTS and acceptance authority MUST NOT be bypassed.\n"
    )
    return header + yaml.safe_dump(charter, sort_keys=False, allow_unicode=True, width=100)


def _plan_harnesses(plan: AdopterPlan) -> set:
    """The ONE mode-aware harness set — used by BOTH the CLAUDE.md/.cursor emission and
    _build_adoption_state's root-harness pin, so the charter and adoption-state can never
    declare disjoint harness sets (adopter_wiring_validator treats that as a blocking
    contradiction)."""
    if plan.orchestration_mode == "flow":
        return {plan.flow_author.harness, plan.flow_judge.harness}
    return {r.harness for r in plan.llm_roles.values()}


def _bind_flow_role(cfg: dict, binding: LLMRole) -> None:
    """Fill ONE flow tooling block from a binding — agent_kind mirrors harness; capability_ref
    and the headless routing NAMES are set-or-POP exactly like the legacy [C2 B-2] idiom (a
    changed binding must never inherit a stale template ref)."""
    cfg["agent_kind"] = binding.harness
    cfg["harness"] = binding.harness
    cfg["provider"] = binding.provider
    cfg["model"] = binding.model
    if binding.capability_ref:
        cfg["capability_ref"] = binding.capability_ref
    else:
        cfg.pop("capability_ref", None)
    for key, val in (("endpoint", binding.endpoint), ("endpoint_env", binding.endpoint_env),
                     ("api_key_env", binding.api_key_env)):
        if val:
            cfg[key] = val
        else:
            cfg.pop(key, None)


def _build_flow_charter(plan: AdopterPlan, template_text: str) -> str:
    """Flow charter: parse templates/flow/mission-charter.flow.yaml → bind author (plan +
    deliver) and judge (plan_review + qa) → answers-driven qa/eval/budget → dump. The
    template's PINNED/expert values are preserved verbatim: plan/plan_review sandbox
    read_only + reasoning_effort, deliver/qa sandbox + timeout_seconds, qa.loop.max_rounds,
    plan_review.nonconvergence_review_threshold, approved_scope.explicitly_out_of_scope,
    auto_pass_rules.clean_pass_auto_advance false, mandatory_checkpoints_added []."""
    charter = yaml.safe_load(template_text)
    charter["mission"]["id"] = plan.mission_id
    charter["mission"]["goal"] = plan.intent_goal
    charter["autonomy"]["level"] = plan.autonomy_level

    charter["budget"]["max_fix_rounds_total"] = plan.budget["max_fix_rounds_total"]
    charter["budget"]["max_wall_clock_minutes"] = plan.budget["max_wall_clock_minutes"]
    if "max_api_usd" in plan.budget:
        charter["budget"]["max_api_usd"] = plan.budget["max_api_usd"]
    else:
        charter["budget"].pop("max_api_usd", None)

    tooling = charter["tooling"]
    _bind_flow_role(tooling["plan"], plan.flow_author)
    _bind_flow_role(tooling["deliver"], plan.flow_author)
    _bind_flow_role(tooling["plan_review"], plan.flow_judge)
    _bind_flow_role(tooling["qa"], plan.flow_judge)

    tooling["deliver"]["tools"] = list(plan.deliver_tools)
    if plan.qa_tools:
        tooling["qa"]["tools"] = list(plan.qa_tools)
    else:
        tooling["qa"].pop("tools", None)
    tooling["qa"]["write_allowlist"] = list(plan.qa_write_allowlist)
    tooling["qa"]["do_not_touch"] = list(plan.qa_do_not_touch)

    tooling["eval"]["cmd"] = plan.eval_cmd
    tooling["eval"]["timeout_seconds"] = plan.eval_timeout

    # intent_contract (I3: confirmed flag from plan only; the engine never auto-confirms).
    charter["intent_contract"] = {
        "goal": plan.intent_goal,
        "standard": plan.intent_standard,
        "proof_of_done": plan.intent_proof,
        "confirmed_by_human": plan.intent_confirmed,
        "confirmed_at": plan.intent_confirmed_at,
    }

    header = (
        f"# Mission charter for {plan.adopter_name} — generated by adopter_init.py "
        f"(orchestration_mode: flow)\n"
        f"# Schema: aidazi/schemas/mission-charter.schema.json (flow branch). Fill/tune values\n"
        f"# as the project evolves; the 9 flow MANDATORY_CHECKPOINTS fire implicitly and MUST\n"
        f"# NOT be bypassed (process/flow-loop.md §4.3).\n"
    )
    return header + yaml.safe_dump(charter, sort_keys=False, allow_unicode=True, width=100)


# ---- AGENTS.md (modeled on examples/minimal-greenfield/AGENTS.md; aidazi/ mount) ---- #
# The default Control Plane load directive — ONE constant shared by BOTH mode variants of
# AGENTS.md so the block is BYTE-IDENTICAL across modes (the mode-blind
# control_plane_validator validates exactly this block; its forbid list already covers the
# flow docs).
_CONTROL_PLANE_LOAD_BLOCK = """```control-plane-load
allow:
  - AGENTS.md
  - .orchestrator/control/state.json
  - .orchestrator/control/intents.jsonl
  - .orchestrator/control/roadmap-state.json
  - .orchestrator/control/roadmap-mutations.jsonl
  - .orchestrator/control/checkpoints-index.json
  - charter.yaml
  - docs/current/adoption-state.md
  - docs/current/agent_context_guide.md
on_demand:
  - aidazi/process/control-plane-routing.md
  - aidazi/schemas/control-plane-intent.schema.json
  - aidazi/schemas/control-plane-state.schema.json
  - aidazi/schemas/roadmap-state.schema.json
  - aidazi/schemas/roadmap-mutation.schema.json
forbid:
  - aidazi/role-cards/**
  - aidazi/process/delivery-loop.md
  - aidazi/process/campaign-loop.md
  - aidazi/process/flow-loop.md
  - aidazi/governance/flow-governance.md
  - docs/action_bank.md
  - docs/handoff.md
  - docs/10-handoff.md
  - docs/research-briefs/**
  - docs/proposals/**
  - docs/sprints/**
  - .orchestrator/audit/**
  - .runs/**
  - eval/runs/**
```"""


def _build_agents_md(plan: AdopterPlan) -> str:
    return f"""# AGENTS.md — {plan.adopter_name} (aidazi consumer)

Generated by `adopter_init.py`. A fresh coding-agent session reads this first at cold-start.
By default it is a lightweight Control Plane Session, not one of the five delivery roles.

## §1 Project identification

```yaml
project_name: {plan.adopter_name}
adopter_track: {plan.track}
framework_version: {FRAMEWORK_VERSION}
charter_path: ./charter.yaml
```

## §2 Framework governance chain (role/on-demand load)

Default Control Plane Sessions do not `@`-include the full governance chain. When a session is
explicitly activated as a role session, load these in order:

1. `aidazi/governance/constitution-core.md` (always-load kernel; full `aidazi/governance/constitution.md` on-demand per its triggers)
2. `aidazi/governance/authoring-kernel.md` (always-load kernel; full `aidazi/governance/doc_governance.md` on-demand per context_briefing §2.6)
3. `aidazi/governance/context_briefing.md`

Then the session loads its role card from `aidazi/role-cards/`.

## §3A Default Control Plane Session

When the human has not explicitly activated a role, the session classifies the natural-language
request, records the interpreted intent, reads the small control state index, and dispatches or
prepares the correct role/runner path. It is not a sixth role and does not sign role artifacts.

{_CONTROL_PLANE_LOAD_BLOCK}

## §3 Adopter-side state ledgers (load at cold-start)

@./docs/current/adoption-state.md          — per-Δ status; override registry
@./docs/current/agent_context_guide.md     — per-task reading lists

Runtime invariants and domain taxonomy are role/on-demand context, not default Control Plane context.

## §4 5-role chain registry

This project instantiates all 5 roles per `charter.yaml` `tooling`. The default Control Plane
Session helps the human decide which role prompt to launch next. See `charter.yaml` for each
role's harness/provider/model binding.

## §5 Two-loop discipline

This project uses the **Delivery Loop** (Concept 2). If an Auto Loop is added later it is named
distinctly per §1.7-E.

## §6 Adopter-specific overrides

See `docs/current/adoption-state.md`. We diverge from nothing in the §1.7 hard set.

## §7 Cold-start read order

Default Control Plane: this file → `.orchestrator/control/state.json` if present →
`docs/current/adoption-state.md` + `docs/current/agent_context_guide.md`.

Explicit role session: this file → `aidazi/governance/constitution-core.md` →
`aidazi/governance/authoring-kernel.md` → `aidazi/governance/context_briefing.md` →
`docs/current/adoption-state.md` → the relevant role card (the always-load kernel trio; full
`constitution.md` / `doc_governance.md` load on-demand per their triggers).

---

End of AGENTS.md.
"""


def _build_agents_md_flow(plan: AdopterPlan) -> str:
    """FLOW-mode AGENTS.md sibling: §1 carries `orchestration_mode: flow` + the
    machine-readable mode marker comment (absent marker = delivery); §4 is the flow 4-role
    registry (distinct-naming rule, flow-governance §2); §5 names the Flow Loop distinctly
    (§1.7-E). The control-plane-load block is the SHARED constant — byte-identical to the
    delivery variant's."""
    return f"""# AGENTS.md — {plan.adopter_name} (aidazi consumer)

<!-- aidazi-orchestration-mode: flow -->

Generated by `adopter_init.py`. A fresh coding-agent session reads this first at cold-start.
By default it is a lightweight Control Plane Session, not one of the four flow roles.

## §1 Project identification

```yaml
project_name: {plan.adopter_name}
adopter_track: {plan.track}
orchestration_mode: flow
framework_version: {FRAMEWORK_VERSION}
charter_path: ./charter.yaml
```

## §2 Framework governance chain (role/on-demand load)

Default Control Plane Sessions do not `@`-include the full governance chain. When a session is
explicitly activated as a role session, load these in order:

1. `aidazi/governance/constitution-core.md` (always-load kernel; full `aidazi/governance/constitution.md` on-demand per its triggers)
2. `aidazi/governance/authoring-kernel.md` (always-load kernel; full `aidazi/governance/doc_governance.md` on-demand per context_briefing §2.6)
3. `aidazi/governance/context_briefing.md`

Then the session loads its role card from `aidazi/role-cards/`.

## §3A Default Control Plane Session

When the human has not explicitly activated a role, the session classifies the natural-language
request, records the interpreted intent, reads the small control state index, and dispatches or
prepares the correct role/runner path. It is not a fifth role and does not sign role artifacts.

{_CONTROL_PLANE_LOAD_BLOCK}

## §3 Adopter-side state ledgers (load at cold-start)

@./docs/current/adoption-state.md          — per-Δ status; override registry
@./docs/current/agent_context_guide.md     — per-task reading lists

Runtime invariants and domain taxonomy are role/on-demand context, not default Control Plane context.

## §4 Flow 4-role chain registry

This project instantiates the FLOW chain (`orchestration_mode: flow`) per `charter.yaml`
`tooling`: **Flow Plan Agent** (`tooling.plan`), **Flow Plan-Review Agent**
(`tooling.plan_review`), **Flow Deliver Agent (Implementer)** (`tooling.deliver` — it WRITES
CODE; distinct from the delivery chain's Tech-Lead Deliver per
`aidazi/governance/flow-governance.md` §2), and **Flow QA Agent** (`tooling.qa`). See
`charter.yaml` for each role's harness/provider/model binding; first run: `FLOW-FIRST-RUN.md`
at the aidazi framework root.

## §5 Loop discipline

This project uses the **Flow Loop** (plan → plan-review → 👤 plan signoff → deliver →
QA/triage loop → 👤 ship signoff), named distinctly per §1.7-E. The legacy Delivery Loop is
not instantiated here; if another loop is added later it is named distinctly too.

## §6 Adopter-specific overrides

See `docs/current/adoption-state.md`. We diverge from nothing in the §1.7 hard set.

## §7 Cold-start read order

Default Control Plane: this file → `.orchestrator/control/state.json` if present →
`docs/current/adoption-state.md` + `docs/current/agent_context_guide.md`.

Explicit role session: this file → `aidazi/governance/constitution-core.md` →
`aidazi/governance/authoring-kernel.md` → `aidazi/governance/context_briefing.md` →
`docs/current/adoption-state.md` → the relevant role card (the always-load kernel trio; full
`constitution.md` / `doc_governance.md` load on-demand per their triggers).

---

End of AGENTS.md.
"""


_CURSOR_RULE = """---
description: aidazi governance — load AGENTS.md at session start
alwaysApply: true
---
This repository is governed by the aidazi delivery engine. At the start of every session,
load ./AGENTS.md and follow its control-plane load directive before doing any work.
"""

_GITIGNORE = """# aidazi runtime + secrets (adopter_init.py)
.orchestrator/
.runs/
.env.local
*.local
.gate/
__pycache__/
"""


def _build_adoption_state(plan: AdopterPlan) -> str:
    # Pin from the SAME mode-aware harness set as the CLAUDE.md/.cursor emission
    # (_plan_harnesses) — charter vs adoption-state must never declare disjoint sets.
    harnesses = sorted({h for h in _plan_harnesses(plan)
                        if h in ("claude_code", "codex", "cursor")})
    pin = ", ".join(harnesses) if harnesses else "claude_code"
    return f"""---
title: Adoption state — {plan.adopter_name}
doc_tier: adopter-state
doc_category: live
status: current
---

<!-- adopter-root-harness: {pin} -->

# Adoption state — {plan.adopter_name}

Track: `{plan.track}`. Generated by `adopter_init.py`.

## Override / divergence registry

No divergences from the §1.7 hard set. Per-Δ status is recorded here as the project evolves.
"""


def _build_onboarding_record(plan: AdopterPlan, probe_rows: Optional[list] = None) -> str:
    probe_summary = "off" if not probe_rows else ", ".join(
        f"{r.role}:{r.status}" for r in probe_rows)
    lines = [
        f"# Onboarding record — {plan.adopter_name}", "",
        "Audit ledger of the `adopter_init.py` bootstrap run.", "",
        "| Step | Result |", "|---|---|",
        "| Scaffold artifacts | generated |",
        f"| Intent contract confirmed_by_human | {str(plan.intent_confirmed).lower()} |",
        f"| Seed brief gate-1 confirmed_by_human | {str(plan.brief_confirmed).lower()} |",
        f"| Facet-A reachability probe | {probe_summary} |",
        "| Exit validators | see docs/current/adoption-readiness.md |",
    ]
    if plan.orchestration_mode == "flow":
        # adopter_init is git-free; the prerequisite is recorded, not performed.
        lines.append("| Flow git prerequisite | the flow engine refuses a non-git target — "
                     "`git init && git add -A && git commit` before the first run |")
    if probe_rows:
        lines += ["", "## Facet-A reachability probe rows", "",
                  "| Role | Harness | Status | Detail |", "|---|---|---|---|"]
        lines += [f"| {r.role} | {r.harness} | {r.status} | {r.detail} |" for r in probe_rows]
    return "\n".join(lines) + "\n"


def _build_adoption_config(plan: AdopterPlan) -> str:
    return _doc_stub(
        plan, "Adoption config",
        "What is configurable and where (charter.yaml for role bindings/autonomy/budgets; "
        "docs/current/adoption-state.md for overrides). Generated by adopter_init.py.")


def _build_agent_context_guide(plan: AdopterPlan) -> str:
    return _doc_stub(
        plan, "Agent context guide",
        "Per-task reading lists for role sessions. Start from the role card under "
        "`aidazi/role-cards/` plus this project's `docs/current/*` domain contracts.")


def _doc_stub(plan: AdopterPlan, title: str, body: str) -> str:
    return f"# {title} — {plan.adopter_name}\n\n{body}\n"


def _build_seed_brief(plan: AdopterPlan) -> str:
    # I3: the confirmed_by_human token is emitted ONLY when the human/answers confirmed gate-1.
    lines = [
        "---",
        f"id: RB-001",
        f"title: {plan.brief_title}",
        f"customer_signed: {str(plan.brief_customer_signed).lower()}",
    ]
    if plan.brief_confirmed:
        lines.append("confirmed_by_human: true")
    else:
        lines.append("confirmed_by_human: false")
    lines += [
        "---", "",
        f"# {plan.brief_title}", "",
        "## Closure contract (goal / standard / proof-of-done)", "",
        f"- **Goal:** {plan.intent_goal}",
        f"- **Standard:** {plan.intent_standard}",
        f"- **Proof of done:** {plan.intent_proof}", "",
        "## Summary", "",
        plan.brief_summary, "",
    ]
    if plan.orchestration_mode == "flow":
        lines += [
            "## Flow requirement seed", "",
            "This file is the flow requirement-document seed — pass it as `--requirement` to "
            "the flow CLI (`aidazi/engine-kit/flow/cli.py`). It is a SEED, not proof of "
            "requirement completeness; the `mission_start` checkpoint retains human authority.",
            ""]
    if not plan.brief_confirmed:
        lines += [
            "> NOTE: gate-1 is NOT signed (`confirmed_by_human: false`). The adopter is not yet "
            "GREEN on the signed-brief check — the human must review and sign this brief.", ""]
    return "\n".join(lines)


def _build_requirements_ledger(plan: AdopterPlan) -> str:
    ledger = {
        "schema_version": "requirement-ledger.v1",
        "project": plan.adopter_name,
        "requirements": [],
        "notes": "Seed ledger generated by adopter_init.py (OW-2/OW-3 default-on). Add PRD-derived "
                 "requirement entries; user-facing entries force functional_acceptance: browser_e2e.",
    }
    return json.dumps(ledger, indent=2) + "\n"


def _slug(name: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-") or "adopter"


# --------------------------------------------------------------------------- #
# I2 guard + materialize (the writers)
# --------------------------------------------------------------------------- #
def assert_writable_dest(dest: str, framework_root: str) -> None:
    """Refuse (InitError -> exit 3) a dest that IS the framework repo, or is nested inside /
    contains framework_root. Runs BEFORE any write (design §2 I2 / R0 B-4)."""
    dest_real = os.path.realpath(dest)
    fr_real = os.path.realpath(framework_root)
    if os.path.isdir(dest) and adoption_status.is_framework_repo(dest):
        raise InitError(f"refusing: {dest!r} looks like the aidazi framework repo itself")
    if dest_real == fr_real:
        raise InitError("refusing: dest is the framework root")
    if dest_real.startswith(fr_real + os.sep):
        raise InitError(f"refusing: dest {dest!r} is nested inside the framework tree {fr_real!r}")
    if fr_real.startswith(dest_real + os.sep):
        raise InitError(f"refusing: framework tree {fr_real!r} is nested inside dest {dest!r} "
                        "(would copy into itself)")


@dataclass
class MaterializeReport:
    """What materialize() did to each artifact — so the caller can tell the human EXACTLY what
    was written vs kept byte-for-byte (brownfield transparency). ``preserved`` is the load-bearing
    one: existing adopter files whose content differs from what we would generate and that we
    deliberately DID NOT rewrite. If any of those are incompatible, the exit validators fail with
    actionable remediation — the tool never silently overwrites governed content."""
    created: list = field(default_factory=list)      # was missing -> written
    preserved: list = field(default_factory=list)    # existed, differs, kept (never clobbered)
    unchanged: list = field(default_factory=list)    # existed, byte-identical -> no-op
    merged: list = field(default_factory=list)       # .gitignore: required patterns appended
    overwritten: list = field(default_factory=list)  # existed, differs, --overwrite forced rewrite

    def render(self) -> str:
        lines = []
        if self.created:
            lines.append(f"  created {len(self.created)} missing file(s): "
                         + ", ".join(sorted(self.created)))
        if self.merged:
            lines.append("  merged .gitignore (appended missing patterns; existing lines kept)")
        if self.preserved:
            lines.append(f"  PRESERVED {len(self.preserved)} existing file(s) byte-for-byte "
                         "(not rewritten): " + ", ".join(sorted(self.preserved)))
            lines.append("    (adopter_init is not a migrator; if a preserved file is incompatible "
                         "the validators below will report it — remediate it by hand or re-run "
                         "with --overwrite to regenerate.)")
        if self.overwritten:
            lines.append(f"  OVERWROTE {len(self.overwritten)} existing file(s) (--overwrite): "
                         + ", ".join(sorted(self.overwritten)))
        return "\n".join(lines)


def _realpath_within(path: str, root_real: str) -> bool:
    real = os.path.realpath(path)
    return real == root_real or real.startswith(root_real + os.sep)


def _assert_target_within_dest(dest_real: str, target: str) -> None:
    """Refuse a write whose RESOLVED path escapes `dest` — a brownfield dest whose `docs/` or
    `aidazi/` is a symlink pointing outside would otherwise let a child write escape dest / land
    in the framework checkout ([R3 B-2])."""
    if not _realpath_within(target, dest_real):
        raise InitError(f"refusing: write target {target!r} escapes dest via a symlink "
                        f"(resolves to {os.path.realpath(target)!r})")


def _assert_not_in_framework(path: str, framework_root: str) -> None:
    """Refuse writing an auxiliary output (e.g. --emit-answers) INTO the framework tree ([R3 B-1])."""
    if _realpath_within(path, os.path.realpath(framework_root)):
        raise InitError(f"refusing: {path!r} is inside the framework tree")


def materialize(artifacts: dict, dest: str, framework_root: str, *, force: bool = False,
                overwrite: bool = False) -> MaterializeReport:
    """The ONLY writer of the artifact tree. Guards the dest first (I2), then for each artifact
    CREATES it if missing, or PRESERVES an existing adopter file byte-for-byte — brownfield
    non-destructiveness (design §6.2 / brownfield-preserve). adopter_init is a BOOTSTRAP, not a
    migrator: on a non-empty (``--force``) dest it fills in only the files that are ABSENT and
    never rewrites governed/wiring/human content that is already there. If a preserved file is
    incompatible with adoption, the exit validators fail with actionable remediation rather than
    the tool silently overwriting it. ``--overwrite`` is the explicit, human-driven escape hatch
    that regenerates existing files. Returns a MaterializeReport of what was created vs kept."""
    assert_writable_dest(dest, framework_root)
    if os.path.isdir(dest) and os.listdir(dest) and not force:
        raise InitError(f"dest {dest!r} is non-empty; pass --force for a brownfield adopter")
    os.makedirs(dest, exist_ok=True)

    dest_real = os.path.realpath(dest)
    report = MaterializeReport()
    for rel, content in sorted(artifacts.items()):
        target = os.path.join(dest, rel)
        _assert_target_within_dest(dest_real, target)  # [R3 B-2] no symlink-escape write
        exists = os.path.exists(target)
        if rel == ".gitignore" and exists:
            # ALWAYS append-merge (append-only; adds missing required patterns) — even under
            # --overwrite. .gitignore is a shared file the tool only ever contributes to, never a
            # tool-authored artifact to regenerate; clobbering it could drop an adopter's ignore
            # patterns (a secrets/build footgun), so it is deliberately handled before the
            # overwrite branch.
            (report.merged if _merge_gitignore(target, content) else report.unchanged).append(rel)
            continue
        if exists and _read_text(target) == content:
            report.unchanged.append(rel)
            continue  # idempotent: byte-identical, no spurious rewrite
        if exists and not overwrite:
            # brownfield non-destructiveness: NEVER clobber an existing adopter file. Create only
            # what is MISSING; keep existing governed/wiring/human content byte-for-byte. A stale
            # or incompatible kept file surfaces via the exit validators (actionable remediation),
            # not by a silent rewrite here ([brownfield-preserve]).
            report.preserved.append(rel)
            continue
        if not exists:
            # create-only-missing via an ATOMIC O_EXCL write: if a concurrent/human writer created
            # this file in the exists→write window, the create fails and we PRESERVE their content
            # byte-for-byte rather than clobbering it (closes the create-path TOCTOU; keeps the
            # brownfield contract even under a race).
            if _create_only_write(target, content):
                report.created.append(rel)
            else:
                report.preserved.append(rel)
            continue
        _atomic_write(target, content)   # exists and --overwrite: the explicit regenerate hatch
        report.overwritten.append(rel)

    _mount_framework(dest, framework_root)
    return report


def _merge_gitignore(target: str, required: str) -> bool:
    """Append any required ignore pattern not already present, preserving the adopter's existing
    .gitignore lines (brownfield non-destructiveness, design §6.2). Returns True iff it appended
    (so materialize can report merged vs unchanged)."""
    existing = _read_text(target)
    have = {ln.strip() for ln in existing.splitlines()}
    additions = [ln for ln in required.splitlines()
                 if ln.strip() and not ln.strip().startswith("#") and ln.strip() not in have]
    if not additions:
        return False
    body = existing.rstrip("\n") + "\n\n# --- added by adopter_init.py ---\n" + \
        "\n".join(additions) + "\n"
    _atomic_write(target, body)
    return True


def _mount_framework(dest: str, framework_root: str) -> None:
    dest_real = os.path.realpath(dest)
    aidazi_dir = os.path.join(dest, "aidazi")
    _assert_target_within_dest(dest_real, aidazi_dir)  # [R3 B-2] aidazi/ must not symlink out
    for sub in FRAMEWORK_MOUNT_DIRS:
        src = os.path.join(framework_root, sub)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(aidazi_dir, sub)
        _assert_target_within_dest(dest_real, dst)
        if os.path.isdir(dst):
            continue  # idempotent: already mounted
        shutil.copytree(src, dst, ignore=_COPY_IGNORE)


def _atomic_write(target: str, content: str) -> None:
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    tmp = target + ".tmp"
    # [R3.2 B-1] O_NOFOLLOW refuses to write THROUGH a symlink at the tmp path — a brownfield
    # dest could pre-plant `AGENTS.md.tmp` -> outside/framework and open("w") would follow it.
    # Combined with materialize's resolved-target check on parent components, this closes the
    # symlink-escape write hole for BOTH artifact writes and --emit-answers.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o644)
    except OSError as exc:
        raise InitError(f"refusing: cannot safely open {tmp!r} for write (symlink / {exc})")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, target)


def _create_only_write(path: str, content: str) -> bool:
    """Atomically create `path` with `content` — O_EXCL, NEVER overwrite. Returns True if THIS call
    created the file, False if it ALREADY EXISTED (a concurrent/human writer created it in the
    check→write window; the caller must NOT clobber it). This closes a TOCTOU on the create-only
    path: `materialize` decides "missing → create" from an `os.path.exists()` check, but a file
    landing before the write would be clobbered by a plain `os.replace`. O_EXCL makes the create
    atomic — a lost race becomes a PRESERVE, honouring the brownfield contract. O_NOFOLLOW refuses
    to create through a symlink."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except FileExistsError:
        return False
    except OSError as exc:
        raise InitError(f"refusing: cannot safely create {path!r} (symlink / {exc})")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    return True


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


# --------------------------------------------------------------------------- #
# run_exit_validators — the four validators + --write-readiness (design §4.2)
# --------------------------------------------------------------------------- #
def run_exit_validators(dest: str, framework_root: str) -> dict:
    """Run the four adoption validators against dest, writing the readiness snapshot (the
    chicken-and-egg §1.2). GUARDS the dest first ([C2 B-4] / I2): the `--write-readiness` call
    is a write site and MUST be behind the same guard as materialize, even on a direct/imported
    call. Returns {name: (ok, detail)} + an aggregate 'green' bool."""
    assert_writable_dest(dest, framework_root)
    results = {}
    charter_path = os.path.join(dest, "charter.yaml")
    cr = charter_validator.validate_file(charter_path)
    results["charter_validator"] = (cr.ok, f"{len(cr.errors)} error(s)")

    wr = adopter_wiring_validator.validate_root(dest)
    results["adopter_wiring_validator"] = (wr.ok, f"{len(wr.errors)} error(s); targets={wr.targets}")

    cp = control_plane_validator.validate_root(dest)
    results["control_plane_validator"] = (cp.ok, f"{len(cp.errors)} error(s)")

    # Write the readiness snapshot (a REQUIRED file produced by --write-readiness), then re-run the
    # aggregate so the snapshot is counted. NOTE (brownfield-preserve exception): this snapshot is
    # a TOOL-OWNED status output, NOT adopter-authored content, so it is deliberately (re)written
    # every run — create-only would leave a stale snapshot that misreports the current adoption
    # state. It is exempt from materialize()'s byte-for-byte preservation (which never touches it);
    # a hand edit to this file is not preserved. See the module docstring's brownfield contract.
    readiness = os.path.join(dest, "docs", "current", "adoption-readiness.md")
    _assert_target_within_dest(os.path.realpath(dest), readiness)  # [R3 B-2]
    # [consolidate B1] the readiness snapshot is written with open(path, "w"), which FOLLOWS a
    # symlink. `_assert_target_within_dest` only proves the RESOLVED path is within dest — a
    # brownfield dest could plant `adoption-readiness.md` as a symlink to a governed file (e.g.
    # `-> ../../AGENTS.md`, resolving IN dest) and the refresh would clobber the referent, breaking
    # the preserve contract. A symlink at this tool-owned path is anomalous; refuse fail-closed
    # (exit 3) rather than write THROUGH it.
    if os.path.islink(readiness):
        raise InitError(f"refusing: {readiness!r} is a symlink; the readiness snapshot is a "
                        f"tool-owned regular file and must never be written through a symlink "
                        f"(it would clobber the symlink's target)")
    pre = adoption_status.validate_adoption(dest)
    adoption_status.write_readiness_snapshot(pre, readiness)   # create the required file
    status = adoption_status.validate_adoption(dest)           # re-validate with it present
    # [R3 B-4] re-render the snapshot from the FINAL report so its content reflects the actual
    # (green) state, not the stale pre-readiness report that recorded readiness as missing.
    adoption_status.write_readiness_snapshot(status, readiness)
    results["adoption_status"] = (status.ok, "" if status.ok else "see remediation below")

    green = status.ok
    return {"results": results, "green": green, "status_render": status.render()}


# --------------------------------------------------------------------------- #
# Reachability probe (Cluster 3) — off | binary | live. Live is env-gated (I4).
# --------------------------------------------------------------------------- #
LIVE_PROBE_ENV = "AIDAZI_ADOPTER_INIT_LIVE_PROBE"
_HARNESS_BINARY = {"claude_code": "claude", "codex": "codex", "cursor": "cursor-agent",
                   "kimi": "kimi"}


@dataclass(frozen=True)
class ProbeRow:
    role: str
    harness: str
    status: str   # "reachable" | "warn" | "skipped"
    detail: str


def _probe_bindings(plan: AdopterPlan) -> list:
    """The (role, binding) rows the probe iterates: the 5 legacy roles, or the two flow
    bindings (author = plan+deliver, judge = plan_review+qa) — one row per binding."""
    if plan.orchestration_mode == "flow":
        return [("author", plan.flow_author), ("judge", plan.flow_judge)]
    return list(plan.llm_roles.items())


def _load_local_env(root: str, filenames=(".env.local", ".env")) -> dict:
    """Minimal KEY=VALUE loader for a gitignored .env.local/.env under `root` (zero deps).
    Returns a DICT; does NOT mutate os.environ. Mirrors run_loop.load_local_env, which is NOT
    imported here — a leaf tool must not import the runtime/scheduler (I7). Secret VALUES stay
    out of any committed file; this only surfaces them from the gitignored file to the probe."""
    out: dict = {}
    for name in filenames:
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key = key.strip()
                    if key.startswith("export "):
                        key = key[len("export "):].strip()
                    val = val.strip()
                    # strip only MATCHED surrounding quotes (mirror run_loop.load_local_env — [C3.2 N-1])
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if key and key not in out:
                        out[key] = val
        except OSError:
            continue
    return out


def run_reachability_probe(plan: AdopterPlan, depth: str, *, env=None, writer=None,
                           dotenv_roots=None) -> list:
    """Advisory Facet-A reachability probe. NEVER crashes the bootstrap and NEVER makes a
    network call unless depth == 'live' AND the env flag is set (I4). off => []; binary =>
    local `<cli> --version` / shutil.which (no network, no key); live (env-gated) => a bounded
    zero-cost GET <base_url>/models for headless roles (the only tier that can detect a dead
    HTTP key — [R0 N-2]). For the live tier, keys/endpoints are resolved from `.env.local`
    files under `dotenv_roots` (exported vars still win) — [C3 B-1]."""
    env = os.environ if env is None else env
    writer = writer or (lambda s: None)
    if depth == "off":
        return []
    if depth == "live" and env.get(LIVE_PROBE_ENV) != "1":
        # I4: no network without the flag. Downgrade to binary (advisory), never abort/network.
        writer(f"[probe] --probe live requires {LIVE_PROBE_ENV}=1; running the binary tier "
               f"(no network) instead.\n")
        depth = "binary"
    if depth == "live" and dotenv_roots:
        merged: dict = {}
        for r in dotenv_roots:
            merged.update(_load_local_env(r))
        merged.update(env)  # an already-exported var always wins over the file
        env = merged
    rows = []
    for role, b in _probe_bindings(plan):
        if b.harness == "headless":
            if depth == "live":
                rows.append(_probe_headless_live(role, b, env))
            else:
                rows.append(ProbeRow(role, b.harness, "skipped",
                                     "headless: binary tier cannot probe an HTTP endpoint/key"))
        else:
            rows.append(_probe_cli(role, b.harness))
    for r in rows:
        writer(f"[probe] {r.role:<10} {r.harness:<11} {r.status:<9} {r.detail}\n")
    return rows


def _probe_cli(role: str, harness: str) -> "ProbeRow":
    exe = _HARNESS_BINARY.get(harness, harness)
    found = shutil.which(exe)
    if not found:
        return ProbeRow(role, harness, "warn", f"{exe!r} not on PATH (install the harness CLI)")
    try:
        ver = _bounded_version_probe(found)
        return ProbeRow(role, harness, "reachable", f"{exe} {ver[:60]}")
    except InitError as exc:  # advisory: a failing --version never crashes the bootstrap
        return ProbeRow(role, harness, "warn", f"{exe} on PATH but --version failed: {exc}")


def _bounded_version_probe(executable: str, timeout_s: int = 20) -> str:
    """Bounded `<exe> --version` in its own process group (mirrors quickfix
    QuickfixAdapter.probe_version, which is an ABC method not callable standalone). No network.
    Fail-closed on launch failure / timeout / non-zero exit."""
    import signal
    import subprocess
    try:
        proc = subprocess.Popen([executable, "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
    except OSError as exc:
        raise InitError(f"could not launch: {exc}")
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        raise InitError(f"timed out after {timeout_s}s (process group killed)")
    if proc.returncode != 0:
        raise InitError(f"exit {proc.returncode}: {((out or '') + (err or '')).strip()[:120]}")
    return ((out or "") + (err or "")).strip()


def _probe_headless_live(role: str, b: "LLMRole", env) -> "ProbeRow":
    """Bounded zero-cost GET <base_url>/models using the named api_key_env. REAL network — only
    reached when the env flag is set. Advisory: a dead key becomes a 'warn' row, never a crash."""
    import urllib.error
    import urllib.request
    base = b.endpoint or env.get(b.endpoint_env or "", "")
    if not base:
        return ProbeRow(role, b.harness, "warn", "no base_url (endpoint/endpoint_env unset)")
    api_key = env.get(b.api_key_env or "", "")
    if b.api_key_env and not api_key:
        # [C3 B-1] never fabricate 'reachable' from an unauthenticated request — a named key that
        # resolves empty (env + .env.local) cannot be proven; report a truthful warn.
        return ProbeRow(role, b.harness, "warn",
                        f"api_key_env {b.api_key_env!r} unset (checked env + .env.local) — "
                        f"cannot prove the key")
    url = base.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as resp:
            return ProbeRow(role, b.harness, "reachable", f"GET {url} -> HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        return ProbeRow(role, b.harness, "warn", f"GET {url} -> HTTP {exc.code} (check {b.api_key_env})")
    except Exception as exc:  # noqa: BLE001 - advisory, any network error is a warn row
        return ProbeRow(role, b.harness, "warn", f"GET {url} failed: {exc}")


# --------------------------------------------------------------------------- #
# Interactive answer collection (Cluster 3) — prompts for the genuine choices only
# --------------------------------------------------------------------------- #
_INTERACTIVE_ROLES = ("research", "deliver", "dev", "review", "acceptance")
_ROLE_DEFAULTS = {
    "research": ("claude_code", "anthropic", "claude-opus-4-8", "anthropic-opus-judge"),
    "deliver": ("claude_code", "anthropic", "claude-opus-4-8", "anthropic-opus-judge"),
    "dev": ("claude_code", "anthropic", "claude-sonnet-4-6", "anthropic-sonnet-dev"),
    "review": ("codex", "openai", "gpt-5.5", "openai-gpt5-codex"),
    "acceptance": ("codex", "openai", "gpt-5.5", "openai-gpt5-codex"),
}


def collect_answers_interactive(framework_root: str, *, reader=None, writer=None) -> dict:
    """Prompt for ONLY the genuine human choices; return a validated answers DICT (§5.1).
    I3: the intent-contract confirm + the brief gate-1 sign-off are set true ONLY when the
    human types yes; the tool never defaults them true."""
    reader = reader or input
    _w = writer or sys.stdout.write

    def ask(label, default=None):
        return _ask(reader, _w, label, default)

    _w("aidazi adopter bootstrap — answer the project's genuine choices.\n\n")
    name = ask("Adopter/project name (kebab-case)") or "adopter"
    track = ask("Track [type_a|type_b|type_c|type_a_b_hybrid]", "type_a")
    greenfield = _ask_bool(reader, _w, "Greenfield (empty repo)?", True)

    _w("\nIntent contract (the customer's north star):\n")
    goal = ask("  Goal (one line)")
    standard = ask("  Standard (how good is good enough)")
    proof = ask("  Proof of done (observable outcome)")
    intent_confirmed = _ask_bool(reader, _w, "  Confirm the intent contract (you, the human)?", False)
    brief_signed = _ask_bool(reader, _w, "  Sign the seed research brief now (gate 1)?", False)

    _w("\nAutonomy + scope:\n")
    level = ask("  Autonomy level", "human_on_the_loop")
    subsprints = _ask_list(reader, _w, "  First milestone sub-sprint ids", ["S1"])
    layers = _ask_list(reader, _w, "  Layers allowed",
                       ["prompt_projection", "skill_state", "semantic_planner"])
    modules = _ask_list(reader, _w, "  Modules in scope (repo paths)", ["src"])
    out_of_scope = _ask_list(reader, _w, "  Explicitly out of scope (optional)", [])
    fix_rounds = _ask_int(reader, _w, "  Budget: max fix rounds total", 3)
    wall = _ask_int(reader, _w, "  Budget: max wall-clock minutes", 240)

    _w("\nEval command (orchestrator runs it for F5 evidence):\n")
    _w("  CWD is the per-gate ARTIFACTS dir, NOT the work repo — anchor repo-bound\n"
       "  checks with $EVAL_REPO_DIR (exported by the orchestrator).\n")
    eval_cmd = ask("  Eval cmd", 'cd "$EVAL_REPO_DIR" && python -m pytest -q')
    if "EVAL_REPO_DIR" not in eval_cmd and "EVAL_RUN_DIR" not in eval_cmd:
        _w("  NOTE: this cmd references neither $EVAL_REPO_DIR nor $EVAL_RUN_DIR —\n"
           "  it will run in the artifacts dir, not your repo. Prefix with\n"
           '  `cd "$EVAL_REPO_DIR" && ` if it should run against the repo.\n')
    eval_to = _ask_int(reader, _w, "  Eval timeout seconds", 600)

    scope = {"subsprint_sequence": subsprints, "layers_allowed": layers,
             "modules_in_scope": modules}
    if out_of_scope:
        scope["explicitly_out_of_scope"] = out_of_scope
    data = {
        "adopter_name": name, "track": track, "greenfield": greenfield,
        "intent_contract": {"goal": goal, "standard": standard, "proof_of_done": proof,
                            "confirmed_by_human": intent_confirmed, "confirmed_at": None},
        "autonomy": {"level": level, "approved_scope": scope,
                     "budget": {"max_fix_rounds_total": fix_rounds, "max_wall_clock_minutes": wall}},
        "eval": {"cmd": eval_cmd, "timeout_seconds": eval_to},
        "research_brief": {"title": f"{name} seed brief", "summary": goal,
                           "confirmed_by_human": brief_signed, "customer_signed": brief_signed},
    }

    _w("\nRole execution bindings (validated vs the model registry + harness-name denylist):\n")
    for _attempt in range(3):
        data["llm_roles"] = _collect_roles(reader, _w)
        errs = _capability_preflight(data, framework_root)
        if not errs:
            break
        _w("  Role/charter validation errors — fix these:\n")
        for e in errs:
            _w(f"    - {e}\n")
    else:
        raise InitError("role bindings still invalid after 3 attempts")
    return data


#: Flow binding defaults (harness, provider, model, capability_ref) — the flow template's
#: author/judge pairing (independence: different harness AND model, validator-enforced).
_FLOW_BINDING_DEFAULTS = {
    "author": ("claude_code", "anthropic", "claude-opus-4-8", "anthropic-opus-judge"),
    "judge": ("codex", "openai", "gpt-5.6-terra", "openai-gpt56-terra-qa"),
}


def collect_answers_interactive_dispatch(framework_root: str, *, reader=None,
                                         writer=None) -> dict:
    """Thin mode dispatcher for main()'s interactive branch: asks ONLY the
    orchestration-mode question (default delivery = today's flow untouched), then delegates
    to the mode's collector. The legacy collector keeps its EXACT prompt sequence."""
    reader = reader or input
    _w = writer or sys.stdout.write
    for _ in range(3):
        raw = _ask(reader, _w, "Orchestration mode [delivery|flow]", "delivery").strip().lower()
        if raw in ("delivery", "flow"):
            break
        _w(f"  {raw!r} is not a mode; enter 'delivery' or 'flow'.\n")
    else:
        raise InitError("invalid orchestration mode after 3 attempts")
    if raw == "flow":
        return collect_answers_interactive_flow(framework_root, reader=reader, writer=_w)
    return collect_answers_interactive(framework_root, reader=reader, writer=_w)


def collect_answers_interactive_flow(framework_root: str, *, reader=None, writer=None) -> dict:
    """Prompt for ONLY the genuine FLOW choices; return a validated flow answers DICT.
    I3 discipline identical to the legacy collector: the intent-contract confirm + the brief
    gate-1 sign-off are set true ONLY when the human types yes — never defaulted true."""
    reader = reader or input
    _w = writer or sys.stdout.write

    def ask(label, default=None):
        return _ask(reader, _w, label, default)

    _w("aidazi FLOW-mode adopter bootstrap — answer the project's genuine choices.\n\n")
    name = ask("Adopter/project name (kebab-case)") or "adopter"
    track = ask("Track [type_a|type_b|type_c|type_a_b_hybrid]", "type_a")
    greenfield = _ask_bool(reader, _w, "Greenfield (empty repo)?", True)

    _w("\nIntent contract (the customer's north star):\n")
    goal = ask("  Goal (one line)")
    standard = ask("  Standard (how good is good enough)")
    proof = ask("  Proof of done (observable outcome)")
    intent_confirmed = _ask_bool(reader, _w, "  Confirm the intent contract (you, the human)?", False)
    brief_signed = _ask_bool(reader, _w, "  Sign the seed research brief now (gate 1)?", False)

    _w("\nEval command (the flow engine runs it after deliver and after every triage fix):\n")
    _w("  CWD is the per-gate ARTIFACTS dir, NOT the work repo — anchor repo-bound\n"
       "  checks with $EVAL_REPO_DIR (exported by the orchestrator).\n")
    eval_cmd = ask("  Eval cmd", 'cd "$EVAL_REPO_DIR" && python -m pytest -q')
    if "EVAL_REPO_DIR" not in eval_cmd and "EVAL_RUN_DIR" not in eval_cmd:
        _w("  NOTE: this cmd references neither $EVAL_REPO_DIR nor $EVAL_RUN_DIR —\n"
           "  it will run in the artifacts dir, not your repo. Prefix with\n"
           '  `cd "$EVAL_REPO_DIR" && ` if it should run against the repo.\n')
    eval_to = _ask_int(reader, _w, "  Eval timeout seconds", 600)

    _w("\nBudget:\n")
    fix_rounds = _ask_int(reader, _w, "  Max fix rounds total", 6)
    wall = _ask_int(reader, _w, "  Max wall-clock minutes", 480)

    data = {
        "adopter_name": name, "track": track, "greenfield": greenfield,
        "orchestration_mode": "flow",
        "intent_contract": {"goal": goal, "standard": standard, "proof_of_done": proof,
                            "confirmed_by_human": intent_confirmed, "confirmed_at": None},
        "eval": {"cmd": eval_cmd, "timeout_seconds": eval_to},
        "research_brief": {"title": f"{name} seed brief", "summary": goal,
                           "confirmed_by_human": brief_signed, "customer_signed": brief_signed},
    }

    _w("\nFlow role bindings (author = plan + deliver; judge = plan_review + qa;\n"
       "independence: DIFFERENT harness AND model, validator-enforced):\n")
    for _attempt in range(3):
        flow: dict = {
            "author": _collect_flow_binding(reader, _w, "author (plan + deliver)",
                                            _FLOW_BINDING_DEFAULTS["author"]),
            "judge": _collect_flow_binding(reader, _w, "judge (plan_review + qa)",
                                           _FLOW_BINDING_DEFAULTS["judge"]),
        }
        wl = _ask_list(reader, _w, "  QA write_allowlist globs (outside the eval-collection "
                       "root; disjoint from do_not_touch)",
                       ["qa-artifacts/**", "docs/qa-reports/**"])
        dnt = _ask_list(reader, _w, "  QA do_not_touch globs (your functional-code surface)",
                        ["src/**"])
        tools = _ask_list(reader, _w, "  Deliver tools", list(_FLOW_WRITER_TOOLS_DEFAULT))
        flow["qa"] = {"write_allowlist": wl, "do_not_touch": dnt}
        flow["deliver_tools"] = tools
        flow["budget"] = {"max_fix_rounds_total": fix_rounds, "max_wall_clock_minutes": wall}
        data["flow"] = flow
        errs = _capability_preflight(data, framework_root)
        if not errs:
            break
        _w("  Flow binding/charter validation errors — fix these:\n")
        for e in errs:
            _w(f"    - {e}\n")
    else:
        raise InitError("flow bindings still invalid after 3 attempts")
    return data


def _collect_flow_binding(reader, _w, label: str, defaults: tuple) -> dict:
    dh, dp, dm, dc = defaults
    _w(f"  [{label}]\n")
    entry = {"harness": _ask(reader, _w, "    harness", dh),
             "provider": _ask(reader, _w, "    provider", dp),
             "model": _ask(reader, _w, "    model", dm)}
    cap = _ask(reader, _w, "    capability_ref (blank = none)", dc)
    if cap:
        entry["capability_ref"] = cap
    if entry["harness"] == "headless":
        for key, lab in (("endpoint", "    endpoint (base URL, blank if using endpoint_env)"),
                         ("endpoint_env", "    endpoint_env (env var NAME)"),
                         ("api_key_env", "    api_key_env (env var NAME)")):
            val = _ask(reader, _w, lab, "")
            if val:
                entry[key] = val
    return entry


def _collect_roles(reader, _w) -> dict:
    roles = {}
    for role in _INTERACTIVE_ROLES:
        dh, dp, dm, dc = _ROLE_DEFAULTS[role]
        _w(f"  [{role}]\n")
        entry = {"harness": _ask(reader, _w, "    harness", dh),
                 "provider": _ask(reader, _w, "    provider", dp),
                 "model": _ask(reader, _w, "    model", dm)}
        cap = _ask(reader, _w, "    capability_ref (blank = none)", dc)
        if cap:
            entry["capability_ref"] = cap
        if entry["harness"] == "headless":
            for key, label in (("endpoint", "    endpoint (base URL, blank if using endpoint_env)"),
                               ("endpoint_env", "    endpoint_env (env var NAME)"),
                               ("api_key_env", "    api_key_env (env var NAME)")):
                val = _ask(reader, _w, label, "")
                if val:
                    entry[key] = val
        roles[role] = entry
    return roles


def _capability_preflight(data: dict, framework_root: str) -> list:
    """Offline (registry + denylist) validation of the tentative answers: schema + the charter
    capability gate, MODE-dispatched — flow answers validate the IN-MEMORY flow charter
    (charter_validator self-dispatches on orchestration_mode; its error text IS the wizard's
    rejection text, single source of truth for the independence ERRORs) plus the flow writer
    tool-grant check. Returns error strings, or [] if clean."""
    try:
        _validate_answers_schema(data, framework_root)
    except InitError as exc:
        return [str(exc)]
    plan = _plan_from_data(data)
    templates = load_templates(framework_root)
    # [R3 B-1] validate the charter IN-MEMORY (validate_charter is pure) — no temp-file write,
    # so the interactive preflight has no write site at all.
    if plan.orchestration_mode == "flow":
        charter = yaml.safe_load(_build_flow_charter(plan, templates["flow_charter"]))
    else:
        charter = yaml.safe_load(_build_charter(plan, templates["charter"]))
    rep = charter_validator.validate_charter(charter)
    errs = [] if rep.ok else [getattr(e, "render", lambda: str(e))() for e in rep.errors]
    if plan.orchestration_mode == "flow":
        errs.extend(_flow_writer_tool_errors(plan))
    return errs


def _flow_writer_tool_errors(plan: AdopterPlan) -> list:
    """[Codex R2-1] fail-closed at ANSWER time: a claude_code-backed flow WRITER
    (deliver = author, qa = judge) whose effective tools grant lacks 'Bash' can never run
    its gates or commit — a headless claude_code session auto-denies Bash without an
    explicit grant (sandbox workspace_write covers only file edits), and the flow engine
    REFUSES such a spawn fail-closed (engine-kit/flow/engine.py pre-spawn guard). The
    defaults always include Bash, so this fires only on explicit overrides."""
    errs = []
    for key, binding, tools in (("deliver", plan.flow_author, plan.deliver_tools),
                                ("qa", plan.flow_judge, plan.qa_tools)):
        if binding.harness != "claude_code":
            continue
        if "Bash" not in (tools or []):
            errs.append(
                f"tooling.{key} is claude_code-backed but its tools grant {tools!r} lacks "
                f"'Bash' — a headless claude_code session auto-denies Bash without an "
                f"explicit grant, so the writer cannot run gates or commit; the flow engine "
                f"refuses such a spawn. Include 'Bash' (default: "
                f"{list(_FLOW_WRITER_TOOLS_DEFAULT)})")
    return errs


def _ask(reader, writer, label: str, default=None) -> str:
    suffix = f" [{default}]" if default not in (None, "") else ""
    writer(f"{label}{suffix}: ")
    try:
        val = reader()
    except EOFError:
        val = ""
    val = (val or "").strip()
    return val if val else (default if default is not None else "")


def _ask_bool(reader, writer, label: str, default: bool) -> bool:
    ans = _ask(reader, writer, f"{label} (yes/no)", "yes" if default else "no")
    return ans.strip().lower() in ("y", "yes", "true", "1")


def _ask_list(reader, writer, label: str, default: list) -> list:
    ans = _ask(reader, writer, f"{label} (comma-separated)", ", ".join(default) if default else "")
    if not ans:
        return list(default)
    return [x.strip() for x in ans.split(",") if x.strip()]


def _ask_int(reader, writer, label: str, default: int) -> int:
    # [C3 B-3] a controlled bounded re-prompt so a typo (int('abc')) never crashes the bootstrap
    # into an uncaught traceback — it stays a controlled refusal.
    for _ in range(3):
        raw = _ask(reader, writer, label, str(default))
        try:
            return int(raw)
        except (TypeError, ValueError):
            writer(f"  {raw!r} is not an integer; enter a whole number.\n")
    raise InitError(f"invalid integer for {label!r} after 3 attempts")


# --------------------------------------------------------------------------- #
# Orchestration-mode postcondition + flow epilogue (design D4 / Codex R1-2+R2-2+R3-1)
# --------------------------------------------------------------------------- #
_MODE_MARKER_RE = re.compile(r"<!--\s*aidazi-orchestration-mode:\s*([A-Za-z_-]+)\s*-->")


def _disk_orchestration_mode(dest: str) -> tuple:
    """(charter_mode, agents_mode) read from DISK after materialize. charter.yaml:
    orchestration_mode value, absent/unparseable = delivery. AGENTS.md: the machine-readable
    marker comment, absent = delivery."""
    charter_mode = "delivery"
    try:
        charter = yaml.safe_load(_read_text(os.path.join(dest, "charter.yaml")))
    except yaml.YAMLError:
        charter = None
    if isinstance(charter, dict):
        raw = charter.get("orchestration_mode")
        if raw is not None:
            charter_mode = raw if isinstance(raw, str) else "invalid"
    m = _MODE_MARKER_RE.search(_read_text(os.path.join(dest, "AGENTS.md")))
    agents_mode = m.group(1) if m else "delivery"
    return charter_mode, agents_mode


def _mode_postcondition_failures(dest: str, requested_mode: str) -> list:
    """[Codex R1-2 + R2-2] fail-closed mode postcondition, NEVER an implicit overwrite:
    after materialize, the on-disk charter mode AND the AGENTS.md mode marker must BOTH
    equal the requested mode — a brownfield run whose preserved tree is the OTHER mode
    (flow request over a preserved legacy tree, or delivery request over a preserved flow
    tree) is rc 2 with remediation, not a silent mixed-mode scaffold. For a flow request it
    ALSO re-checks the on-disk writer tool grants ([Codex R3-1]) — a PRESERVED charter can
    carry a grant the answers-time preflight never saw."""
    failures = []
    charter_mode, agents_mode = _disk_orchestration_mode(dest)
    for label, got in (("charter.yaml", charter_mode), ("AGENTS.md", agents_mode)):
        if got != requested_mode:
            failures.append(
                f"preserved {label} is {got} but this run requested orchestration mode "
                f"{requested_mode}; re-run with --overwrite to regenerate it, or use a "
                f"different dest")
    if requested_mode == "flow":
        failures.extend(_disk_flow_writer_grant_failures(dest))
    return failures


def _disk_flow_writer_grant_failures(dest: str) -> list:
    """[Codex R3-1] the answers-time Bash preflight cannot see a PRESERVED brownfield
    charter, and the flow engine refuses a claude_code writer grant lacking Bash only at
    spawn time — so a flow scaffold must re-check the DISK charter's deliver/qa grants or
    rc 0 could hand over a structurally unusable flow tree. Effective harness = harness with
    truthy agent_kind fallback (the runtime idiom); the tools value is normalized EXACTLY
    like the flow engine's _role_routing (dict → its allow list; list/tuple → list;
    else [])."""
    failures = []
    try:
        charter = yaml.safe_load(_read_text(os.path.join(dest, "charter.yaml")))
    except yaml.YAMLError:
        return failures  # unparseable already fails the mode check (= delivery ≠ flow)
    tooling = charter.get("tooling") if isinstance(charter, dict) else None
    if not isinstance(tooling, dict):
        return failures
    for key in ("deliver", "qa"):
        rc = tooling.get(key)
        if not isinstance(rc, dict):
            continue
        eff = rc.get("harness") or rc.get("agent_kind") or ""
        if eff != "claude_code":
            continue
        raw_tools = rc.get("tools")
        if isinstance(raw_tools, dict):
            tools = [str(t) for t in (raw_tools.get("allow") or [])]
        elif isinstance(raw_tools, (list, tuple)):
            tools = [str(t) for t in raw_tools]
        else:
            tools = []
        if "Bash" not in tools:
            failures.append(
                f"on-disk charter tooling.{key} is claude_code-backed but its tools grant "
                f"{raw_tools!r} lacks 'Bash' — the flow engine refuses such a writer spawn "
                f"(a headless claude_code session auto-denies Bash without an explicit "
                f"grant); re-run with --overwrite to regenerate charter.yaml, or use a "
                f"different dest")
    return failures


def _print_flow_epilogue(dest: str, plan: AdopterPlan, writer) -> None:
    """Honest flow handoff ([Codex R1-5]): adopter_init stays git-free — it never runs git.
    If dest is not a git repo (read-only os.path check; never affects rc), print the exact
    prerequisite FIRST (the flow engine refuses a non-git target), then hand off to the flow
    CLI with the seed brief as the requirement document (FLOW-FIRST-RUN.md §2)."""
    writer("\nAll checks GREEN (four validators + intent confirmation). Next (flow mode):\n")
    if not os.path.exists(os.path.join(dest, ".git")):
        writer("  - PREREQUISITE: the flow engine refuses a non-git target — initialize "
               "the repo first:\n"
               "      git init && git add -A && git commit -m \"bootstrap\"\n")
    brief_rel = os.path.join("docs", "research-briefs",
                             f"RB-001-{_slug(plan.adopter_name)}.md")
    writer("  - review charter.yaml, then start the first flow with the seed brief as the\n"
           "    requirement document (see FLOW-FIRST-RUN.md §2 at the aidazi framework root):\n"
           f"      python aidazi/engine-kit/flow/cli.py --charter charter.yaml --repo-dir . \\\n"
           f"        --requirement {brief_rel} --flow-id first-flow\n")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _artifact_manifest(artifacts: dict) -> str:
    return "\n".join(f"  {rel}" for rel in sorted(artifacts)) + \
        f"\n  aidazi/ (framework mount: {', '.join(FRAMEWORK_MOUNT_DIRS)})"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Scaffold a new aidazi adopter to four-validator GREEN, from an answers file "
                    "or interactively. Supports orchestration_mode delivery (default; the 5-role "
                    "chain) and flow (the 4-role flow chain).")
    parser.add_argument("dest", help="target adopter directory (created if absent)")
    parser.add_argument("--answers", default=None,
                        help="path to answers.json (schema §7.1; orchestration_mode: 'flow' for "
                             "a flow-mode adopter); omit for interactive prompts")
    parser.add_argument("--framework-root", default=None,
                        help="framework source root (default: derived from this file's location)")
    parser.add_argument("--force", action="store_true",
                        help="allow a non-empty dest (brownfield): create only missing files, "
                             "preserve every existing file byte-for-byte")
    parser.add_argument("--overwrite", action="store_true",
                        help="explicit escape hatch: regenerate (clobber) existing TOOL-AUTHORED "
                             "artifacts instead of preserving them — off by default. .gitignore is "
                             "always append-merged (never clobbered); the adoption-readiness "
                             "snapshot is always refreshed by the validators.")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the artifact manifest and exit; write nothing")
    parser.add_argument("--probe", choices=["off", "binary", "live"], default=None,
                        help="Facet-A reachability probe depth (default: off for --answers, "
                             "binary for interactive; live is env-gated by "
                             f"{LIVE_PROBE_ENV}=1)")
    parser.add_argument("--emit-answers", default=None,
                        help="write the resolved answers to this path (interactive: for reuse)")
    args = parser.parse_args(argv)

    framework_root = os.path.abspath(args.framework_root or _FRAMEWORK_ROOT_DEFAULT)
    interactive = args.answers is None
    probe_depth = args.probe or ("binary" if interactive else "off")
    try:
        if interactive:
            # [C3 B-2] interactive requires a TTY to read prompts; --emit-answers does NOT make
            # a non-TTY no-answers invocation interactive.
            if not sys.stdin.isatty():
                raise InitError("no --answers and stdin is not a TTY; pass --answers <file.json>")
            data = collect_answers_interactive_dispatch(framework_root)
            if args.emit_answers:
                emit_path = os.path.abspath(args.emit_answers)
                _assert_not_in_framework(emit_path, framework_root)  # [R3 B-1] never write into framework
                _atomic_write(emit_path, json.dumps(data, indent=2) + "\n")
                sys.stdout.write(f"[adopter_init] wrote answers -> {args.emit_answers}\n")
            plan = _plan_from_data(data)
        else:
            plan = load_answers(args.answers, framework_root)

        templates = load_templates(framework_root)
        probe_rows = [] if args.dry_run else run_reachability_probe(
            plan, probe_depth, writer=sys.stdout.write,
            dotenv_roots=[os.getcwd(), os.path.abspath(args.dest)])
        artifacts = build_artifacts(plan, templates, probe_rows)
        if args.dry_run:
            sys.stdout.write("Artifact manifest (dry-run; nothing written):\n")
            sys.stdout.write(_artifact_manifest(artifacts) + "\n")
            return 0
        # Guard BEFORE any write (I2).
        assert_writable_dest(args.dest, framework_root)
        report = materialize(artifacts, args.dest, framework_root,
                             force=args.force, overwrite=args.overwrite)
        # run_exit_validators is a write site too (the readiness snapshot) and can raise InitError
        # via the resolved-target guard — e.g. a brownfield dest that PRESERVES a pre-existing
        # readiness symlink escaping dest. Keep it inside the guarded block so that refusal surfaces
        # as the documented exit 3, not an uncaught crash (exit-code contract 0/2/3).
        outcome = run_exit_validators(args.dest, framework_root)
    except InitError as exc:
        sys.stderr.write(f"[adopter_init] REFUSED: {exc}\n")
        return 3

    sys.stdout.write(f"\nadopter_init: scaffolded {args.dest}\n\n")
    materialize_render = report.render()
    if materialize_render:
        sys.stdout.write(materialize_render + "\n\n")
    for name, (ok, detail) in outcome["results"].items():
        sys.stdout.write(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}\n")
    # [R3 B-3] the four validators do not check the INTENT-contract signature (only the brief
    # token); enforce it end-to-end here so the tool never reports GREEN with an unconfirmed
    # intent contract. I3-consistent: this is a truthful gate, never an auto-confirm.
    intent_ok = plan.intent_confirmed
    if not intent_ok:
        sys.stdout.write("  [FAIL] intent contract  confirmed_by_human is false\n")
    # [Codex R1-2 + R2-2 + R3-1] orchestration-mode postcondition, read from DISK: the
    # materialized (possibly PRESERVED) charter + AGENTS.md must both carry the requested
    # mode, and a flow tree's writer grants must be spawnable — fail-closed (rc 2 +
    # remediation), never an implicit overwrite.
    mode_failures = _mode_postcondition_failures(args.dest, plan.orchestration_mode)
    for mf in mode_failures:
        sys.stdout.write(f"  [FAIL] orchestration mode  {mf}\n")
    if outcome["green"] and intent_ok and not mode_failures:
        if plan.orchestration_mode == "flow":
            _print_flow_epilogue(args.dest, plan, sys.stdout.write)
        else:
            sys.stdout.write("\nAll checks GREEN (four validators + intent confirmation). Next: "
                             "review charter.yaml, then run the first loop.\n")
        return 0
    sys.stdout.write("\nNOT green — remediation:\n")
    if not intent_ok:
        sys.stdout.write("  - intent contract is not confirmed (confirmed_by_human: false) — the "
                         "authorized human must confirm the intent contract.\n")
    for mf in mode_failures:
        sys.stdout.write(f"  - {mf}\n")
    if not outcome["green"]:
        sys.stdout.write(outcome["status_render"] + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
