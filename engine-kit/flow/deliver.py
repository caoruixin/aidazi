#!/usr/bin/env python3
"""flow.deliver — the Cluster C deliver_pending handler (flow-orchestration
PLAN §4.2 deliver_pending / §6 cluster 4; flow-loop.md §4.3 #3/#4/#6).

Registered over the Cluster A stub exclusively through the chassis extension
APIs (``wire(engine)``). The step sequence:

1. entry ``engine._assert_signoff_fresh()`` — a stale/unsigned signoff fires
   the ``plan_signoff`` checkpoint resuming at the INTERRUPTED state.
2. **engine PLAN audit commit** (R2 P1-1 + R3 P0-5 + verification C-P1-2):
   the engine-materialized PLAN documents sit UNTRACKED after signing; before
   any baseline is recorded the engine (a) asserts the workspace is clean
   except the RECORDED materialization manifest (``state.plan_doc.files`` —
   exact path → sha256 written at plan-materialization time; any other
   change, INCLUDING a foreign file under docs/plans/<flow_id>/, ⇒
   deliver_gate_hard_fail listing the offending paths), (b) re-verifies every
   to-be-committed file byte-exact against its recorded sha and commits
   EXACTLY that set through an ISOLATED index (GIT_INDEX_FILE — the real
   index/worktree are never touched), engine-signed and clock-deterministic,
   (c) post-verifies commit parent == pre-commit HEAD and changed-path set ==
   exactly the manifest files BEFORE the ref moves (update-ref with the old
   value = CAS), and (d) records the whole thing through the ENGINE effect
   journal
   (``state.engine_effects``): intent persisted → effect executed → post
   fingerprint verified → done-mark + baseline committed in ONE persist.
   Crash reconciliation: workspace still at the intent's pre-fingerprint ⇒
   REDO; HEAD verifies as this exact audit commit ⇒ skip (mark done);
   anything else ⇒ ``inflight_recovery``.
3. record ``pre_deliver_baseline`` (full workspace fingerprint, strict —
   detached HEAD refused) — refreshed ONLY when a NEW plan version is
   committed (a re-scoped/re-signed plan starts a fresh envelope epoch), and
   ONLY after the pre-epoch delta ``old_baseline..HEAD`` passes the scope
   guard under the LIVE envelope (verification C-P1-1: the pre-scope-gate
   failure paths — blocked verdict / AdapterError / schema-invalid — leave
   commits that were never gated; a re-epoch must never silently exempt
   them, and protected surfaces are never epoch-relative).
4. spawn ``deliver`` (workspace_write; ``prompts.project_deliver_prompt``;
   skill grants arrive via the Cluster B spawn charter provider).
5. **scope 闸** over pre_deliver_baseline..HEAD + the working tree
   (``scope_guard.check_scope``): violation ⇒ CLASSIFIED fire
   (``fire_scope_checkpoint``, G2 P1-1) BEFORE the eval gate — a
   protected-BASELINE hit (``scope_guard.redline_hits``) fires
   ``forbidden_list_redline`` (revert/abort only, flow-loop.md §4.3 #5;
   mixed hits: redline wins); charter-scope hits fire ``scope_deviation``
   (actions per flow-loop.md §4.3 #4).
6. **eval 门**: the engine deterministically runs charter ``tooling.eval.cmd``
   with the SAME CWD contract as the legacy driver (CWD = the per-gate
   artifacts dir; $EVAL_RUN_DIR = that dir; $EVAL_REPO_DIR = the work repo —
   driver._run_eval_cmd / PR #19), bounded timeout, stdout/stderr captured to
   the run dir and the evidence (cmd, exit, tail sha) audited. Failure ⇒ ONE
   bounded re-spawn of deliver with the failure tail in the prompt
   (``eval_retry_used`` persisted BEFORE the retry; the retry passes back
   through freshness + the scope guard); second failure ⇒
   ``deliver_gate_hard_fail``. (Honest crash window: a crash between arming
   the retry and the retry spawn re-enters WITHOUT the tail text — the
   persisted budget, not the prompt enrichment, is the contract; the tail
   survives in the eval evidence files.)
7. dirty-tree check: deliver must have COMMITTED (commits are the delivery
   unit) — a dirty tree ⇒ deliver_gate_hard_fail.
8. capture the QA round-1 baseline (clean-HEAD workspace fingerprint into
   ``state.qa_round_baseline``) → ``qa_pending`` (Cluster D's stub boundary).

A ``blocked`` deliver verdict ⇒ deliver_gate_hard_fail carrying the reason.

The ``retry`` decision applier (flow-loop.md §4.3 #6) RECONCILES before
re-entering the dispatching state: an open mutating-role InFlightOp whose
recomputed workspace fingerprint differs from the pre-spawn record REFUSES the
retry and fires ``inflight_recovery`` instead (never a blind respawn over a
moved workspace); an identical fingerprint clears the op and resumes. The
human retry grant is the ONLY reset of the eval-retry budget.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from typing import Any, Optional

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))   # engine-kit/flow/
_ENGINE_KIT_DIR = os.path.dirname(_THIS_DIR)             # engine-kit/
if _ENGINE_KIT_DIR not in sys.path:
    sys.path.insert(0, _ENGINE_KIT_DIR)

try:
    from . import prompts, scope_guard  # noqa: E402
    from .engine import (  # noqa: E402
        CHECKPOINT_INFLIGHT_RECOVERY, EXIT_PAUSED, FlowEngine)
    from .ledger import LEDGER_FILENAME, RoundLedger  # noqa: E402
    from .state import (  # noqa: E402
        EFFECT_DONE, EFFECT_INTENT, MUTATING_ROLES, ROLE_DELIVER,
        STATE_DELIVER_PENDING, STATE_QA_PENDING, EffectJournalEntry,
        FlowHardFail, workspace_fingerprint, worktree_status)
except ImportError:  # pragma: no cover - script execution (no package context)
    if _THIS_DIR not in sys.path:
        sys.path.insert(0, _THIS_DIR)
    import prompts  # noqa: E402
    import scope_guard  # noqa: E402
    from engine import (  # noqa: E402
        CHECKPOINT_INFLIGHT_RECOVERY, EXIT_PAUSED, FlowEngine)
    from ledger import LEDGER_FILENAME, RoundLedger  # noqa: E402
    from state import (  # noqa: E402
        EFFECT_DONE, EFFECT_INTENT, MUTATING_ROLES, ROLE_DELIVER,
        STATE_DELIVER_PENDING, STATE_QA_PENDING, EffectJournalEntry,
        FlowHardFail, workspace_fingerprint, worktree_status)

CHECKPOINT_SCOPE_DEVIATION = "scope_deviation"
CHECKPOINT_FORBIDDEN_LIST_REDLINE = "forbidden_list_redline"

#: scope_deviation remedies (G2 P2-4): extend_scope is bound in the decision
#: schema but v1 registers NO applier — the engine refuses it fail-closed
#: before journaling, so the checkpoint must not advertise it as an option.
_SCOPE_DEVIATION_OPTIONS_MD = (
    "- revert_and_resume (target fingerprint; effect-journaled revert)\n"
    "- abort (rationale)\n"
    "\n"
    "(extend_scope is schema-bound but NOT ingestible in v1 — no registered "
    "applier; the engine refuses it fail-closed before journaling. Widening "
    "the envelope in v1 means revert or abort + re-plan.)")

#: forbidden_list_redline remedies (flow-loop.md §4.3 #5): revert/abort ONLY —
#: there is NO acceptance path for a Tier-0 protected-surface touch.
_REDLINE_OPTIONS_MD = (
    "- revert_and_resume (target fingerprint; effect-journaled revert)\n"
    "- abort (rationale)\n"
    "\n"
    "(There is NO acceptance path for a Tier-0 protected-surface touch — "
    "no extend/re-scope action exists at this checkpoint.)")

#: Engine-effect kind for the deliver-entry PLAN audit commit (R3 P0-5).
EFFECT_PLAN_AUDIT_COMMIT = "plan_audit_commit"

#: Deterministic engine author identity for the PLAN audit commit.
PLAN_COMMIT_AUTHOR_NAME = "aidazi-flow-engine"
PLAN_COMMIT_AUTHOR_EMAIL = "flow-engine@aidazi.invalid"
#: Deterministic subject prefix — the crash-reconciliation verifier keys on it.
PLAN_COMMIT_SUBJECT_PREFIX = "docs(flow): PLAN audit commit"

#: The eval gate stays BOUNDED even when the charter omits/mangles
#: tooling.eval.timeout_seconds (the validator owns the shape warning).
DEFAULT_EVAL_TIMEOUT_SECONDS = 3600
_EVAL_TAIL_LINES = 40
_EVAL_TAIL_MAX_CHARS = 4000
_LIST_CAP = 20


def _cap_list(items: list[str], cap: int = _LIST_CAP) -> str:
    shown = ", ".join(items[:cap])
    if len(items) > cap:
        shown += f" (+{len(items) - cap} more)"
    return shown


class DeliverStep:
    """The Cluster C handler bundle for one FlowEngine instance."""

    def __init__(self, engine: FlowEngine):
        self.engine = engine

    # ------------------------------------------------------------------ #
    # Shared plumbing.
    # ------------------------------------------------------------------ #
    def _ledger(self) -> RoundLedger:
        return RoundLedger.load_or_create(
            os.path.join(self.engine.run_dir, LEDGER_FILENAME),
            self.engine.flow_id,
            schema=(self.engine.schemas or {}).get("round_ledger"))

    def _git(self, args: list[str], *, env: Optional[dict] = None,
             check: bool = True) -> tuple[int, str, str]:
        proc = subprocess.run(["git", "-C", self.engine.repo_dir, *args],
                              capture_output=True, text=True, env=env,
                              check=False)
        if check and proc.returncode != 0:
            raise FlowHardFail(
                f"git {' '.join(args)} failed: "
                f"{proc.stderr.strip() or proc.stdout.strip()}")
        return proc.returncode, proc.stdout, proc.stderr

    def _status_paths(self) -> list[tuple[str, str]]:
        """Working-tree delta as (XY, path) pairs — the SAME enumeration the
        workspace fingerprint uses (state.worktree_status; verification
        C-P2-3: one shared notion of "dirty")."""
        return worktree_status(self.engine.repo_dir)

    # ------------------------------------------------------------------ #
    # deliver_pending — the handler.
    # ------------------------------------------------------------------ #
    def step_deliver(self) -> Optional[int]:
        eng = self.engine
        st = eng.state
        eng._assert_signoff_fresh()

        led = self._ledger()
        manifest = led.scope_manifest or {}
        dnt_patterns = [str(x) for x in (manifest.get("do_not_touch") or [])]
        # Fail-closed PRE-SPAWN: an unenforceable glob or unusable protected
        # baseline must not cost a whole deliver session to discover.
        try:
            dnt_compiled = scope_guard.compile_do_not_touch(dnt_patterns)
            protected = scope_guard.load_flow_protected()
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"scope-gate preflight failed: {exc.reason}", st.state)

        rc = self._plan_audit_entry(dnt_compiled, protected)
        if rc is not None:
            return rc  # inflight_recovery / pre-epoch scope_deviation pause

        eval_cmd = str((((eng.charter.get("tooling") or {}).get("eval"))
                        or {}).get("cmd") or "")
        if not eval_cmd:
            raise eng._gate_hard_fail(
                "flow charter carries no tooling.eval.cmd — the deliver eval "
                "gate cannot run (fail-closed)", st.state)

        grant = [str(s)
                 for s in ((st.skill_grant or {}).get("accepted") or [])]
        retry_tail = ""
        while True:
            prompt = prompts.project_deliver_prompt(
                flow_id=eng.flow_id,
                mission=(eng.charter.get("mission") or {}),
                plan_doc=dict(st.plan_doc or {}),
                locked_decisions=list(
                    manifest.get("locked_decisions") or []),
                do_not_touch=dnt_patterns,
                deliberately_not_delivered=list(
                    manifest.get("deliberately_not_delivered") or []),
                eval_cmd=eval_cmd,
                granted_skills=grant,
                qa_round_context="",
                eval_retry_context=retry_tail)
            verdict = eng._spawn(ROLE_DELIVER, prompt, "deliver")

            blocked = verdict.get("blocked")
            if blocked:
                raise eng._gate_hard_fail(
                    f"deliver reported BLOCKED: {blocked.get('reason')}",
                    st.state)

            rc = self._scope_gate(dnt_compiled, protected)
            if rc is not None:
                return rc  # scope_deviation pause

            # Explicit pre-eval freshness (Cluster B contract: freshness is
            # asserted before eval gates, not only at mutating spawns).
            eng._assert_signoff_fresh()
            label = f"deliver-s{st.spawn_count:04d}"
            ok, tail = self._run_eval_gate(label=label, cmd=eval_cmd)
            if ok:
                break
            if not st.eval_retry_used:
                # Persist the burned retry BEFORE the re-spawn: a crash in
                # between must never mint a second in-envelope retry.
                st.eval_retry_used = True
                eng._audit("eval_retry_armed", {
                    "label": label,
                    "tail_sha256": hashlib.sha256(
                        tail.encode("utf-8")).hexdigest()})
                eng._save_state()
                retry_tail = tail
                continue
            raise eng._gate_hard_fail(
                f"eval gate (charter tooling.eval.cmd) failed after the "
                f"single permitted deliver re-spawn; latest failure tail:\n"
                f"{tail}", st.state)

        dirty = sorted({p for _s, p in self._status_paths()})
        if dirty:
            raise eng._gate_hard_fail(
                f"deliver returned with an UNCOMMITTED tree — commits are the "
                f"delivery unit (commit discipline); dirty path(s): "
                f"{_cap_list(dirty)}", st.state)

        try:
            st.qa_round_baseline = workspace_fingerprint(eng.repo_dir)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"QA round-1 baseline capture failed: {exc.reason}", st.state)
        st.state = STATE_QA_PENDING
        eng._audit("deliver_complete", {
            "commit_refs": list(verdict.get("commit_refs") or []),
            "known_not_done": list(verdict.get("known_not_done") or []),
            "e2e_smoke": dict(verdict.get("e2e_smoke") or {}),
            "eval_retry_used": st.eval_retry_used,
            "qa_round_baseline_head": st.qa_round_baseline.head_oid,
        })
        eng._save_state()
        return None

    # ------------------------------------------------------------------ #
    # Deliver entry: PLAN audit commit + pre-deliver baseline (R3 P0-5).
    # ------------------------------------------------------------------ #
    def _plan_audit_entry(self, dnt_compiled: list,
                          protected: Any) -> Optional[int]:
        eng = self.engine
        st = eng.state
        rc = self._reconcile_plan_commit_effect()
        if rc is not None:
            return rc

        # ONLY the engine-materialized manifest (plan_doc.files: exact path →
        # sha256, recorded at materialization time) counts as PLAN dirt
        # (verification C-P1-2): a foreign file under docs/plans/<flow_id>/ is
        # ordinary non-PLAN dirt and hard-fails — it is NEVER absorbed into an
        # engine-signed commit or baselined as trusted.
        files_map = {str(k): str(v) for k, v in
                     ((st.plan_doc or {}).get("files") or {}).items()}
        if not files_map:
            raise eng._gate_hard_fail(
                "state carries no engine-materialized PLAN file manifest "
                "(plan_doc.files) — cannot verify what the engine audit "
                "commit would absorb (fail-closed)", st.state)
        status = self._status_paths()
        plan_dirty = sorted({p for _s, p in status if p in files_map})
        others = sorted({p for _s, p in status if p not in files_map})
        if others:
            raise eng._gate_hard_fail(
                f"deliver entry requires a workspace clean except the "
                f"ENGINE-MATERIALIZED PLAN documents (the recorded "
                f"plan_doc.files manifest under docs/plans/{eng.flow_id}/**) "
                f"— the engine audit commit must never absorb unrelated or "
                f"foreign work into a trusted baseline; offending "
                f"change(s): {_cap_list(others)}", st.state)

        if plan_dirty:
            # C-P1-1: a dirty plan manifest means a NEW plan version is about
            # to be committed and the envelope baseline RE-EPOCHED. The
            # pre-epoch committed delta old_baseline..HEAD must FIRST pass
            # the scope guard under the LIVE envelope — the blocked /
            # AdapterError / schema-invalid paths hard-fail BEFORE the
            # per-attempt scope gate, so a re_scope can otherwise route
            # never-gated commits (incl. protected surfaces) past the guard
            # forever. Protected surfaces are never epoch-relative.
            if st.pre_deliver_baseline is not None:
                rc = self._pre_epoch_scope_gate(dnt_compiled, protected)
                if rc is not None:
                    return rc
            self._run_plan_commit_effect(plan_dirty)
        elif st.pre_deliver_baseline is None:
            try:
                st.pre_deliver_baseline = workspace_fingerprint(eng.repo_dir)
            except FlowHardFail as exc:
                raise eng._gate_hard_fail(
                    f"pre-deliver baseline capture failed: {exc.reason}",
                    st.state)
            eng._audit("pre_deliver_baseline", {
                "head_oid": st.pre_deliver_baseline.head_oid,
                "symbolic_ref": st.pre_deliver_baseline.symbolic_ref})
            eng._save_state()
        return None

    def _run_plan_commit_effect(self, plan_paths: list[str]) -> None:
        """Intent → execute → verify → done, with the done-mark and the fresh
        pre_deliver_baseline committed in ONE atomic persist."""
        eng = self.engine
        st = eng.state
        plan_doc = st.plan_doc or {}
        plan_sha = str(plan_doc.get("sha256") or "")
        version = plan_doc.get("version")
        if not plan_sha:
            raise eng._gate_hard_fail(
                "no PLAN document recorded in state at deliver entry "
                "(fail-closed)", st.state)
        # EVERY file the audit commit is about to freeze must be byte-exactly
        # the engine-materialized version recorded in the plan_doc.files
        # manifest (verification C-P1-2): a tampered/missing manifest file is
        # a refusal, never an engine-signed absorption. (``plan_paths`` ⊆ the
        # manifest by construction — the entry gate filtered on it.)
        files_map = {str(k): str(v) for k, v in
                     (plan_doc.get("files") or {}).items()}
        drifted: list[str] = []
        for rel in plan_paths:
            recorded = files_map.get(rel)
            full = os.path.join(eng.repo_dir, rel)
            if recorded is None or not os.path.isfile(full):
                drifted.append(rel)
                continue
            with open(full, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() != recorded:
                    drifted.append(rel)
        if drifted:
            raise eng._gate_hard_fail(
                f"engine PLAN audit commit REFUSED — materialized-file "
                f"manifest verification failed (content drift / missing "
                f"file) for: {_cap_list(drifted)} (fail-closed; the engine "
                f"never signs content it did not write)", st.state)

        try:
            pre = workspace_fingerprint(eng.repo_dir)  # strict: no detach
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"PLAN audit commit pre-fingerprint failed: {exc.reason}",
                st.state)
        key = (f"{EFFECT_PLAN_AUDIT_COMMIT}:{eng.flow_id}:v{version}:"
               f"{plan_sha[:16]}")
        eff = next((e for e in st.engine_effects
                    if e.idempotency_key == key and e.status == EFFECT_INTENT),
                   None)
        if eff is None:
            eff = EffectJournalEntry(
                idempotency_key=key,
                action_kind=EFFECT_PLAN_AUDIT_COMMIT,
                payload={"paths": list(plan_paths),
                         "files": {rel: files_map[rel] for rel in plan_paths},
                         "plan_sha256": plan_sha,
                         "version": version,
                         "parent": pre.head_oid},
                pre_fingerprint=pre,
                status=EFFECT_INTENT)
            st.engine_effects.append(eff)
            eng._audit("effect_intent", {
                "idempotency_key": key,
                "action_kind": EFFECT_PLAN_AUDIT_COMMIT,
                "paths": list(plan_paths)})
            eng._save_state()  # intent persisted BEFORE the effect executes

        oid = self._plan_audit_commit_effect(plan_paths, eff)

        post = workspace_fingerprint(eng.repo_dir, allow_detached=True)
        leftover = sorted({p for _s, p in self._status_paths()})
        if leftover:
            raise eng._gate_hard_fail(
                f"PLAN audit commit left a dirty tree ({_cap_list(leftover)}) "
                f"— the committed path set did not cover the PLAN delta "
                f"(fail-closed)", st.state)
        eff.status = EFFECT_DONE
        eff.post_fingerprint = post
        st.pre_deliver_baseline = post
        eng._audit("plan_audit_commit", {
            "commit": oid,
            "parent": eff.payload.get("parent"),
            "paths": list(plan_paths),
            "plan_sha256": plan_sha,
            "version": version})
        eng._audit("effect_done", {
            "idempotency_key": eff.idempotency_key,
            "action_kind": EFFECT_PLAN_AUDIT_COMMIT,
            "commit": oid})
        eng._save_state()  # done-mark + baseline land in ONE atomic persist

    def _plan_audit_commit_effect(self, plan_paths: list[str],
                                  eff: EffectJournalEntry) -> str:
        """The raw git effect: isolated-index commit of EXACTLY ``plan_paths``,
        verified BEFORE the ref moves. Returns the new commit oid.

        Isolation (R3 P0-5): a temp GIT_INDEX_FILE seeded from HEAD — the real
        index and working tree are never touched; the only repo mutation is the
        final ``update-ref <branch> <new> <old>`` (atomic compare-and-swap
        against the recorded parent, so a concurrently moved ref refuses)."""
        eng = self.engine
        st = eng.state
        pre = eff.pre_fingerprint
        parent = str(eff.payload.get("parent") or pre.head_oid)
        branch = pre.symbolic_ref
        version = eff.payload.get("version")
        plan_sha = str(eff.payload.get("plan_sha256") or "")
        tmp_index = os.path.join(eng.run_dir, "plan-commit.index")
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = tmp_index
        try:
            if os.path.exists(tmp_index):
                os.unlink(tmp_index)
            self._git(["read-tree", parent], env=env)
            self._git(["add", "--", *plan_paths], env=env)
            _rc, tree_out, _err = self._git(["write-tree"], env=env)
            tree = tree_out.strip()
            ts = eng.clock()
            committer_name, committer_email = self._committer_identity()
            commit_env = dict(env)
            commit_env.update({
                "GIT_AUTHOR_NAME": PLAN_COMMIT_AUTHOR_NAME,
                "GIT_AUTHOR_EMAIL": PLAN_COMMIT_AUTHOR_EMAIL,
                "GIT_AUTHOR_DATE": ts,
                "GIT_COMMITTER_NAME": committer_name,
                "GIT_COMMITTER_EMAIL": committer_email,
                "GIT_COMMITTER_DATE": ts,
            })
            msg = (f"{PLAN_COMMIT_SUBJECT_PREFIX}: v{version} "
                   f"[flow {eng.flow_id}]\n\n"
                   f"plan_sha256: {plan_sha}\n"
                   f"engine-signed: {PLAN_COMMIT_AUTHOR_NAME}")
            _rc, oid_out, _err = self._git(
                ["commit-tree", tree, "-p", parent, "-m", msg],
                env=commit_env)
            oid = oid_out.strip()
            # Post-verify BEFORE the ref moves (R3 P0-5): parent linkage +
            # changed-path set exactly the PLAN files.
            _rc, parent_out, _err = self._git(["rev-parse", f"{oid}^"])
            if parent_out.strip() != parent:
                raise eng._gate_hard_fail(
                    f"PLAN audit commit parent {parent_out.strip()[:12]} != "
                    f"pre-commit HEAD {parent[:12]} (fail-closed)", st.state)
            changed = self._commit_changed_paths(oid)
            if changed != set(plan_paths):
                raise eng._gate_hard_fail(
                    f"PLAN audit commit changed-path set "
                    f"{sorted(changed)} != the exact PLAN path set "
                    f"{sorted(plan_paths)} (fail-closed)", st.state)
            self._git(["update-ref", branch, oid, parent])
            # Resync the REAL index for exactly the committed paths (the
            # isolated index never touched it; without this the new HEAD reads
            # as staged deletions). Idempotent — the crash-reconcile skip path
            # redoes it.
            self._sync_index_to_head(plan_paths)
            return oid
        finally:
            try:
                os.unlink(tmp_index)
            except OSError:
                pass

    def _sync_index_to_head(self, paths: list[str]) -> None:
        """Point the REAL index's entries for ``paths`` at HEAD (nothing else
        is touched; worktree bytes already equal the committed bytes)."""
        self._git(["reset", "-q", "HEAD", "--", *paths])

    def _commit_changed_paths(self, oid: str) -> set[str]:
        _rc, out, _err = self._git(
            ["diff-tree", "--no-commit-id", "--no-renames", "-r",
             "--name-only", "-z", oid])
        return {p for p in out.split("\0") if p}

    def _committer_identity(self) -> tuple[str, str]:
        """Deterministic committer resolution: explicit env identity → the
        repo's configured git identity → the engine identity."""
        name = os.environ.get("GIT_COMMITTER_NAME", "").strip()
        email = os.environ.get("GIT_COMMITTER_EMAIL", "").strip()
        if name and email:
            return name, email
        rc_n, out_n, _ = self._git(["config", "user.name"], check=False)
        rc_e, out_e, _ = self._git(["config", "user.email"], check=False)
        if rc_n == 0 and rc_e == 0 and out_n.strip() and out_e.strip():
            return out_n.strip(), out_e.strip()
        return PLAN_COMMIT_AUTHOR_NAME, PLAN_COMMIT_AUTHOR_EMAIL

    def _head_matches_plan_commit(self, eff: EffectJournalEntry) -> bool:
        """Does HEAD verify as EXACTLY this journaled audit commit? (parent
        linkage + changed-path set + engine-signed message content)."""
        rc, out, _err = self._git(["rev-parse", "HEAD"], check=False)
        if rc != 0:
            return False
        head = out.strip()
        rc, out, _err = self._git(["rev-parse", f"{head}^"], check=False)
        if rc != 0 or out.strip() != str(eff.payload.get("parent")):
            return False
        rc2, parents, _err = self._git(
            ["rev-list", "--parents", "-n", "1", head], check=False)
        if rc2 != 0 or len(parents.split()) != 2:
            return False  # merge/root commit is never our audit commit
        try:
            changed = self._commit_changed_paths(head)
        except FlowHardFail:
            return False
        if changed != set(eff.payload.get("paths") or []):
            return False
        rc, body, _err = self._git(["log", "-1", "--format=%B", head],
                                   check=False)
        if rc != 0:
            return False
        return (PLAN_COMMIT_SUBJECT_PREFIX in body
                and f"plan_sha256: {eff.payload.get('plan_sha256')}" in body)

    def _reconcile_plan_commit_effect(self) -> Optional[int]:
        """Resume-time crash reconciliation for the PLAN audit commit
        (redo / skip / half → inflight_recovery)."""
        eng = self.engine
        st = eng.state
        for eff in st.engine_effects:
            if (eff.action_kind != EFFECT_PLAN_AUDIT_COMMIT
                    or eff.status != EFFECT_INTENT):
                continue
            current = workspace_fingerprint(eng.repo_dir, allow_detached=True)
            diff = current.diff(eff.pre_fingerprint)
            if not diff:
                # Workspace still exactly at the recorded pre state: the
                # effect never landed — the normal entry path below REDOES it
                # (the intent entry is reused, not duplicated).
                return None
            if self._head_matches_plan_commit(eff):
                # Crash fell between update-ref and the done persist: the
                # effect verifiably landed — finish the idempotent index
                # resync, then mark done (skip re-execution).
                self._sync_index_to_head(
                    [str(p) for p in (eff.payload.get("paths") or [])])
                current = workspace_fingerprint(
                    eng.repo_dir, allow_detached=True)
                eff.status = EFFECT_DONE
                eff.post_fingerprint = current
                clean = not self._status_paths()
                if clean:
                    # The post state is the trusted epoch baseline only when
                    # nothing else is dirty; otherwise the clean-except-PLAN
                    # assertion right after this fails closed and the human
                    # cleans up before a baseline is recorded.
                    st.pre_deliver_baseline = current
                eng._audit("effect_done", {
                    "idempotency_key": eff.idempotency_key,
                    "action_kind": EFFECT_PLAN_AUDIT_COMMIT,
                    "commit": current.head_oid,
                    "mode": "reconciled_after_crash"})
                eng._save_state()
                continue
            eng._fire_checkpoint(
                CHECKPOINT_INFLIGHT_RECOVERY,
                context_md=(
                    f"The engine PLAN audit commit (idempotency key "
                    f"`{eff.idempotency_key}`) was interrupted HALF-DONE: the "
                    f"workspace moved since the recorded pre-effect "
                    f"fingerprint and HEAD does not verify as the audit "
                    f"commit.\n\n"
                    + eng._fingerprint_diff_md(
                        eff.pre_fingerprint, current, diff)),
                options_md=("- respawn (confirm re-entry after reviewing the "
                            "diff)\n"
                            "- revert_and_resume (target fingerprint)\n"
                            "- abort (rationale)"),
                resume_state=STATE_DELIVER_PENDING,
                reason=(f"half-done engine effect "
                        f"{EFFECT_PLAN_AUDIT_COMMIT!r} "
                        f"({', '.join(diff)})"))
            eng._audit("engine_effect_half_done", {
                "idempotency_key": eff.idempotency_key,
                "fingerprint_diff": diff})
            eng._save_state()
            return EXIT_PAUSED
        return None

    # ------------------------------------------------------------------ #
    # Scope 闸 (PLAN §4.2; flow-loop.md §4.3 #4).
    # ------------------------------------------------------------------ #
    def _scope_gate(self, dnt_compiled: list, protected: Any) -> Optional[int]:
        eng = self.engine
        st = eng.state
        base = st.pre_deliver_baseline
        if base is None:
            raise eng._gate_hard_fail(
                "scope gate reached without a pre-deliver baseline "
                "(chassis invariant broken; fail-closed)", st.state)
        try:
            res = scope_guard.check_scope(
                eng.repo_dir, base.head_oid,
                do_not_touch=dnt_compiled, protected=protected)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"scope guard could not run: {exc.reason}", st.state)
        if res.ok:
            eng._audit("scope_guard_pass", {
                "baseline": base.head_oid,
                "head": res.head_oid,
                "touched": len(res.touched)})
            return None
        return self.fire_scope_checkpoint(
            res,
            intro=("The mechanical scope guard found the deliver change set "
                   "touching the signed plan's do_not_touch globs and/or "
                   "protected surfaces (fired BEFORE the eval gate — "
                   "flow-loop.md §4.3 #4/#5)."),
            resume_state=STATE_DELIVER_PENDING)

    def _pre_epoch_scope_gate(self, dnt_compiled: list,
                              protected: Any) -> Optional[int]:
        """C-P1-1: gate the PRE-EPOCH committed delta (old baseline..HEAD)
        under the LIVE envelope BEFORE the envelope baseline is refreshed —
        never a silent re-epoch past never-gated commits. Committed range
        only: the working tree is separately held to clean-except-verified-
        PLAN by the entry gate that just ran."""
        eng = self.engine
        st = eng.state
        base = st.pre_deliver_baseline
        try:
            res = scope_guard.check_scope(
                eng.repo_dir, base.head_oid,
                do_not_touch=dnt_compiled, protected=protected,
                include_worktree=False)
        except FlowHardFail as exc:
            raise eng._gate_hard_fail(
                f"pre-epoch scope guard could not run: {exc.reason}",
                st.state)
        if res.ok:
            eng._audit("pre_epoch_scope_guard_pass", {
                "baseline": base.head_oid,
                "head": res.head_oid,
                "touched": len(res.touched)})
            return None
        return self.fire_scope_checkpoint(
            res,
            intro=("REFUSED to re-epoch the deliver envelope baseline: the "
                   "PRE-EPOCH committed delta (left behind by an earlier "
                   "deliver attempt that hard-failed BEFORE its scope gate) "
                   "touches do_not_touch globs and/or protected surfaces "
                   "under the live envelope. Protected surfaces are never "
                   "epoch-relative (C-P1-1)."),
            resume_state=STATE_DELIVER_PENDING)

    def fire_scope_checkpoint(self, res: Any, *, intro: str,
                              resume_state: str,
                              phase: Optional[str] = None) -> int:
        """Classify a failing scope-gate result and fire the RIGHT checkpoint
        (G2 verification P1-1): a protected-BASELINE hit
        (``scope_guard.redline_hits`` — quickfix mandatory surfaces ∪ flow
        artifact surfaces) fires ``forbidden_list_redline`` with
        revert_and_resume/abort ONLY (no acceptance path; on MIXED hits
        redline wins — strictest); charter-scope hits (do_not_touch,
        symlink/gitlink conservatism) fire ``scope_deviation``. Shared by the
        deliver gates here and the Cluster D triage gates (qa_loop)."""
        eng = self.engine
        redline = scope_guard.redline_hits(res)
        if redline:
            checkpoint_id = CHECKPOINT_FORBIDDEN_LIST_REDLINE
            options_md = _REDLINE_OPTIONS_MD
            intro = (
                "TIER-0 REDLINE: the change set touches "
                f"{len(redline)} protected-surface path(s) (quickfix "
                "mandatory surfaces ∪ flow artifact surfaces). There is NO "
                "acceptance path for these; any accompanying do_not_touch "
                "hits are subsumed by this stricter checkpoint "
                "(flow-loop.md §4.3 #5).\n\n" + intro)
        else:
            checkpoint_id = CHECKPOINT_SCOPE_DEVIATION
            options_md = _SCOPE_DEVIATION_OPTIONS_MD
        reason = (f"{checkpoint_id}"
                  + (f" (triage {phase})" if phase else "")
                  + f": {res.summary_line()}")
        path, _digest = eng._fire_checkpoint(
            checkpoint_id,
            context_md=intro + "\n\n" + res.render_md(),
            options_md=options_md,
            resume_state=resume_state,
            reason=reason)
        payload = {
            "baseline": res.baseline_oid,
            "head": res.head_oid,
            "do_not_touch_hits": res.do_not_touch_hits,
            "protected_hits": res.protected_hits,
            "special_changes": res.special_changes,
            "checkpoint": os.path.relpath(path, eng.run_dir)}
        if phase:
            payload["phase"] = f"triage-{phase}"
        eng._audit(checkpoint_id, payload)
        eng._save_state()
        return EXIT_PAUSED

    # ------------------------------------------------------------------ #
    # Eval 门 (charter tooling.eval.cmd; CWD contract = driver._run_eval_cmd).
    # ------------------------------------------------------------------ #
    def _run_eval_gate(self, *, label: str, cmd: str) -> tuple[bool, str]:
        """Run the charter eval command deterministically. Returns
        ``(ok, tail)`` — the caller owns retry/hard-fail routing. Evidence
        (stdout/stderr) lands under ``run_dir/eval/runs/<label>/``; the audit
        event records cmd, exit code, and the tail sha256."""
        eng = self.engine
        eval_cfg = ((eng.charter.get("tooling") or {}).get("eval")) or {}
        raw_timeout = eval_cfg.get("timeout_seconds")
        # DELIBERATE semantic deltas vs the legacy driver's _run_eval_cmd
        # (canonical flow wording lands in flow-loop.md with cluster G3):
        # 1. a TIMEOUT is an ordinary eval FAILURE inside the single-retry
        #    envelope (the driver hard-fails immediately on timeout);
        # 2. an absent/malformed charter timeout gets the bounded default
        #    below (the driver runs unbounded when no timeout is configured).
        timeout = (raw_timeout
                   if isinstance(raw_timeout, (int, float))
                   and not isinstance(raw_timeout, bool) and raw_timeout > 0
                   else DEFAULT_EVAL_TIMEOUT_SECONDS)
        eval_run_dir = os.path.join(eng.run_dir, "eval", "runs", label)
        os.makedirs(eval_run_dir, exist_ok=True)
        # The eval CWD contract (driver._run_eval_cmd / PR #19): CWD = the
        # per-gate ARTIFACTS dir, never the work repo; $EVAL_RUN_DIR = that
        # dir; $EVAL_REPO_DIR = the bound work repo for repo-anchored checks.
        env = dict(os.environ)
        env["EVAL_RUN_DIR"] = eval_run_dir
        env["EVAL_REPO_DIR"] = eng.repo_dir
        # E2E P0-1: snapshot the workspace delta BEFORE the eval command runs
        # — anything NEW it leaves in the repo is an ENGINE-side eval
        # byproduct (e.g. python __pycache__), never deliverer/triage work;
        # attributing it to the agent wedged every real python run.
        paths_before = {p for _s, p in self._status_paths()}
        timed_out = False
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=eval_run_dir, env=env,
                capture_output=True, text=True, timeout=timeout)
            stdout, stderr, returncode = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout = (exc.stdout.decode("utf-8", "replace")
                      if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
            stderr = (exc.stderr.decode("utf-8", "replace")
                      if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
            returncode = None
        with open(os.path.join(eval_run_dir, "stdout.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write(stdout or "")
        with open(os.path.join(eval_run_dir, "stderr.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write(stderr or "")
        combined = ((stdout or "") + ("\n" if stdout and stderr else "")
                    + (stderr or "")).strip()
        tail = "\n".join(combined.splitlines()[-_EVAL_TAIL_LINES:])
        if len(tail) > _EVAL_TAIL_MAX_CHARS:
            tail = ("…(truncated; full output in the eval evidence dir)\n"
                    + tail[-_EVAL_TAIL_MAX_CHARS:])
        if timed_out:
            tail = (f"eval cmd timed out after {timeout}s "
                    f"(charter tooling.eval.cmd)\n" + tail).strip()
        ok = (not timed_out) and returncode == 0
        eng._audit("flow_eval_run", {
            "label": label,
            "cmd": cmd,
            "returncode": returncode,
            "timed_out": timed_out,
            "evidence_dir": os.path.relpath(eval_run_dir, eng.run_dir),
            "stdout_sha256": hashlib.sha256(
                (stdout or "").encode("utf-8")).hexdigest(),
            "stderr_sha256": hashlib.sha256(
                (stderr or "").encode("utf-8")).hexdigest(),
            "tail_sha256": hashlib.sha256(tail.encode("utf-8")).hexdigest(),
            "ok": ok,
        })
        self._reconcile_eval_byproducts(label, paths_before)
        return ok, tail

    def _reconcile_eval_byproducts(self, label: str,
                                   paths_before: set) -> None:
        """E2E P0-1: diff the workspace after the eval command against the
        pre-eval snapshot. NEW untracked paths are eval byproducts — AUTO-
        CLEANED (audited; losslessly removable, they did not exist before
        and belong in $EVAL_RUN_DIR). A tracked path the eval command
        touched is NOT losslessly fixable — hard fail with HONEST
        attribution (eval byproducts, never the agent) + remediation text.
        Runs on success AND failure (a failed eval must not leave byproducts
        for the retry attempt's gates to blame on the agent either)."""
        eng = self.engine
        after = self._status_paths()
        new_untracked = sorted({p for s, p in after
                                if s == "??" and p not in paths_before})
        touched_tracked = sorted({p for s, p in after
                                  if s != "??" and p not in paths_before})
        if new_untracked:
            for rel in new_untracked:
                full = os.path.join(eng.repo_dir, rel)
                try:
                    if os.path.islink(full) or os.path.isfile(full):
                        os.unlink(full)
                    elif os.path.isdir(full):
                        shutil.rmtree(full)
                except OSError as exc:
                    raise eng._gate_hard_fail(
                        f"could not clean the eval byproduct {rel!r}: {exc} "
                        f"(fail-closed)", eng.state.state)
                # Prune parent dirs the byproduct left empty (git-invisible,
                # but a truly clean repo is the honest post-state); stop at
                # the first non-empty parent / the repo root.
                parent = os.path.dirname(full)
                repo_norm = os.path.normpath(eng.repo_dir)
                while os.path.normpath(parent) != repo_norm:
                    try:
                        os.rmdir(parent)
                    except OSError:
                        break
                    parent = os.path.dirname(parent)
            eng._audit("eval_byproducts_cleaned", {
                "label": label,
                "paths": new_untracked,
                "remediation": "eval commands should write only to "
                               "$EVAL_RUN_DIR; for python, set "
                               "PYTHONDONTWRITEBYTECODE=1 in the cmd or "
                               "gitignore __pycache__/ in the target repo",
            })
        if touched_tracked:
            raise eng._gate_hard_fail(
                f"the ENGINE's eval command (charter tooling.eval.cmd) "
                f"modified TRACKED repo path(s): "
                f"{_cap_list(touched_tracked)} — these are EVAL BYPRODUCTS, "
                f"not agent work (honest attribution), and a tracked "
                f"modification is not losslessly auto-cleanable. Fix the "
                f"eval cmd: write outputs to $EVAL_RUN_DIR only; for "
                f"python, prefix PYTHONDONTWRITEBYTECODE=1 (fail-closed)",
                eng.state.state)

    # ------------------------------------------------------------------ #
    # Hard-fail checkpoint context (C-P1-1 part 2).
    # ------------------------------------------------------------------ #
    def hard_fail_context(self, state: str) -> str:
        """Best-effort pending-delta summary appended to the
        deliver_gate_hard_fail checkpoint body: the pre-scope-gate failure
        paths (blocked verdict / AdapterError / schema-invalid) can leave
        commits and dirt behind that NO scope gate has seen yet — the human
        deciding retry / re_scope must see them in the checkpoint itself.
        Strictly best-effort (the chassis swallows provider faults)."""
        eng = self.engine
        st = eng.state
        if st is None or state != STATE_DELIVER_PENDING:
            return ""

        def _bullets(items: list[str]) -> list[str]:
            out = [f"- `{p}`" for p in items[:_LIST_CAP]]
            if len(items) > _LIST_CAP:
                out.append(f"- … (+{len(items) - _LIST_CAP} more)")
            return out

        sections: list[str] = []
        base = st.pre_deliver_baseline
        if base is not None:
            try:
                committed, _sp = scope_guard.collect_committed(
                    eng.repo_dir, base.head_oid)
                committed = sorted(set(committed))
            except FlowHardFail:
                committed = None
            if committed is None:
                sections.append("Committed delta: NOT COMPUTABLE — the "
                                "deliver baseline is no longer an ancestor "
                                "of HEAD (history moved).")
            elif committed:
                sections.append("Committed since the deliver baseline "
                                f"(`{base.head_oid[:12]}..HEAD`):\n"
                                + "\n".join(_bullets(committed)))
        try:
            dirty = sorted({p for _s, p in self._status_paths()})
        except FlowHardFail:
            dirty = []
        if dirty:
            sections.append("Uncommitted (staged/unstaged/untracked):\n"
                            + "\n".join(_bullets(dirty)))
        if not sections:
            return ""
        return ("## Pending workspace delta the failed operation left "
                "behind\n"
                "Review BEFORE deciding retry / re_scope — none of this has "
                "passed a scope gate yet; a re-scoped plan's deliver entry "
                "will scope-gate it before any re-epoch.\n\n"
                + "\n\n".join(sections))

    # ------------------------------------------------------------------ #
    # Decision applier: retry (flow-loop.md §4.3 #6).
    # ------------------------------------------------------------------ #
    def apply_retry(self, entry: Any) -> None:
        """deliver_gate_hard_fail → retry. RECONCILES the open mutating-role
        InFlightOp before re-entering the dispatching state (Cluster A note):
        a moved workspace REFUSES the retry and fires ``inflight_recovery``
        instead — the retry decision is consumed, its outcome is the new
        pause. An identical fingerprint clears the op (deliberate abandon of
        the dead attempt) and resumes. The human grant is the ONLY reset of
        the eval-retry budget, and only on the actually-resumed path."""
        eng = self.engine
        st = eng.state
        op = st.in_flight_op
        if op is not None:
            if op.role in MUTATING_ROLES:
                current = workspace_fingerprint(
                    eng.repo_dir, allow_detached=True)
                diff = current.diff(op.pre_spawn_fingerprint)
                if diff:
                    resume_target = ((st.halt or {}).get("halt_resume_state")
                                     or st.state)
                    eng._fire_checkpoint(
                        CHECKPOINT_INFLIGHT_RECOVERY,
                        context_md=(
                            f"A human `retry` decision was REFUSED: the "
                            f"interrupted mutating spawn `{op.attempt_id}` "
                            f"(role `{op.role}`) left the workspace MOVED "
                            f"since its pre-spawn fingerprint — a blind "
                            f"respawn would run over unreviewed changes.\n\n"
                            + eng._fingerprint_diff_md(
                                op.pre_spawn_fingerprint, current, diff)),
                        options_md=("- respawn (confirm re-dispatch after "
                                    "reviewing the diff)\n"
                                    "- revert_and_resume (target "
                                    "fingerprint)\n"
                                    "- abort (rationale)"),
                        resume_state=resume_target,
                        reason=(f"retry refused: in-flight {op.role} spawn "
                                f"over a moved workspace "
                                f"({', '.join(diff)})"))
                    eng._audit("retry_refused_inflight", {
                        "attempt_id": op.attempt_id,
                        "role": op.role,
                        "fingerprint_diff": diff})
                    return
                st.in_flight_op = None  # identical ⇒ deliberate clear + respawn
            else:
                st.in_flight_op = None  # read-only ops never mutate: safe
        st.eval_retry_used = False  # the explicit human grant resets the budget
        eng._resume_from_pause(entry)


def wire(engine: FlowEngine) -> DeliverStep:
    """Register the Cluster C surface on a chassis instance: the deliver
    handler, the retry decision applier, and the hard-fail pending-delta
    context provider (C-P1-1 part 2). ``re_scope``/``abort`` already bind
    deliver_gate_hard_fail via Clusters B/A."""
    step = DeliverStep(engine)
    engine.register_handler(STATE_DELIVER_PENDING, step.step_deliver)
    engine.register_decision_applier("retry", step.apply_retry)
    engine.set_hard_fail_context_provider(step.hard_fail_context)
    return step


__all__ = [
    "CHECKPOINT_SCOPE_DEVIATION",
    "CHECKPOINT_FORBIDDEN_LIST_REDLINE",
    "EFFECT_PLAN_AUDIT_COMMIT",
    "PLAN_COMMIT_AUTHOR_NAME",
    "PLAN_COMMIT_AUTHOR_EMAIL",
    "PLAN_COMMIT_SUBJECT_PREFIX",
    "DEFAULT_EVAL_TIMEOUT_SECONDS",
    "DeliverStep",
    "wire",
]
