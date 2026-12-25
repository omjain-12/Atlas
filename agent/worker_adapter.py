from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from capabilities.action_ledger import ActionOutcomeLedger
from capabilities.budget import compute_reserved_tail, remaining_seconds
from capabilities.runtime_flags import flag_enabled

from .agent_state import AgentState, AgentStatus, AgentType, TaskStep, TaskStepStatus, WorkerReport
from .tracer import ensure_session_run_dir, record_event
from .artifact_evidence import extract_pdf_text, get_run_storage, paths_in_text
from .data_contract import compact_browser_contract, persist_browser_contract
from .run_storage import (
    MAX_INLINE_TEXT_BYTES,
    ArtifactKind,
    AvailabilityStatus,
)

_PLUMBING_FILENAMES = {
    "observations.jsonl",
    "actions.jsonl",
    "trace.jsonl",
    "trace.html",
    "result.json",
}
_TEXT_EXTENSIONS = {".md", ".txt", ".csv", ".json", ".log"}
_INLINE_HANDOFF_LIMIT = 3500
_MAX_DELIVERABLE_CHARS = 24000


def _enum_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "value"):
        value = value.value
    return value if isinstance(value, str) else None


def _origin_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    from urllib.parse import urlparse

    parsed = urlparse(str(url).strip())
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _is_plumbing_artifact(path_str: str) -> bool:
    path = Path(path_str)
    name = path.name.lower()
    if name in _PLUMBING_FILENAMES or (name.startswith("run_") and name.endswith(".jsonl")):
        return True
    parts = {part.lower() for part in path.parts}
    return "screenshots" in parts or "retained" in parts


def _compact_error(msg: str, max_chars: int = 260) -> str:
    text = " ".join(msg.split())
    if "Call log:" in text:
        head, tail = text.split("Call log:", 1)
        clue = ""
        if "intercepts pointer events" in tail:
            snippet = tail.split("intercepts pointer events", 1)[0][-140:]
            clue = f" | blocked by: ...{snippet} intercepts pointer events"
        text = (head.strip() + clue).strip()
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def _build_worker_budget(
    agent_type: AgentType,
    state: AgentState,
    worker_agent: Any = None,
    step: Optional[TaskStep] = None,
) -> Any:
    ctx_rem = remaining_seconds(reserve_tail=True)
    if ctx_rem is not None:
        remaining_total = max(1, int(ctx_rem))
    else:
        elapsed = state.active_elapsed_seconds()
        raw_rem = float(state.max_time_seconds) - elapsed
        if step is not None and flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True):
            raw_rem -= compute_reserved_tail(float(state.max_time_seconds))
        remaining_total = max(1, int(raw_rem))
    remaining = max(1, min(600, remaining_total))
    if (
        step is not None
        and step.contract is not None
        and len(state.plan) > 1
        and flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True)
    ):
        remaining = max(1, min(remaining, int(step.contract.budget.max_wall_seconds)))
    module = getattr(worker_agent, "__module__", "") if worker_agent is not None else ""
    try:
        if agent_type == AgentType.BROWSER and module.startswith("browser_agent"):
            from browser_agent.models import TaskBudget

            max_actions = 60
            if step is not None and step.contract is not None:
                max_actions = max(10, min(80, step.contract.budget.max_model_calls * 2))
            return TaskBudget(max_actions=max_actions, max_time_seconds=remaining)
        if agent_type == AgentType.DESKTOP and module.startswith("desktop_agent"):
            from desktop_agent.models import TaskBudget

            return TaskBudget(max_actions=60, max_time_seconds=remaining, max_llm_calls=120)
    except Exception:
        return None
    return None


class WorkerAdapter:
    """Translates MainAgent steps into worker contracts and extracts rich worker reports."""

    _URL_PATTERN = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
    _UPLOAD_PATTERN = re.compile(r"\b(upload|attach|import|submit)\b", re.IGNORECASE)
    _CONTACT_ACTION_RE = re.compile(
        r"\b(?:draft|e?-?mail|mail|message|contact|phone|call|dial|dm|reach\s+out|send\s+(?:an?\s+)?(?:email|e-?mail|message|mail|text|note))\b",
        re.IGNORECASE,
    )
    _HISTORY_CUE_RE = re.compile(
        r"\b(?:former|previous|previously|used\s+to|past|history|historically|previous\s+job|before\s+joining)\b",
        re.IGNORECASE,
    )

    @staticmethod
    def prepare_step_grants(step: TaskStep, state: AgentState, attempt: int) -> List[Dict[str, Any]]:
        storage = get_run_storage(state)
        if storage is None:
            return []
        attempt_dir = storage.prepare_attempt_dir(step.agent_type.value, step.id, attempt)
        step.attempt_dir = str(attempt_dir)

        step_map = {item.id: item for item in state.plan}
        candidate_ids: List[str] = []
        for dep_id in step.dependencies:
            dep = step_map.get(dep_id)
            if not dep:
                continue
            for art_id in getattr(dep, "produced_artifact_ids", []) or []:
                if art_id not in candidate_ids:
                    candidate_ids.append(art_id)
            for alias in (dep.produced_artifacts or {}).keys():
                rec = storage.resolve_active_artifact(alias)
                if rec and rec.artifact_id not in candidate_ids:
                    candidate_ids.append(rec.artifact_id)

        for rec in storage.manifest.artifacts.values():
            if rec.authority_source == "user_named" and rec.artifact_id not in candidate_ids:
                candidate_ids.append(rec.artifact_id)

        step_text = " ".join(
            [step.description, step.expected_outcome, *step.instructions, *step.constraints]
        )
        urls = WorkerAdapter._URL_PATTERN.findall(step_text) or WorkerAdapter._URL_PATTERN.findall(
            state.task.objective or ""
        )
        wants_upload = bool(WorkerAdapter._UPLOAD_PATTERN.search(step_text))
        upload_origin = urls[0] if (wants_upload and urls) else None

        existing_grants = [
            g for g in storage.manifest.grants.values()
            if g.consumer_step == step.id and not g.released
        ]
        existing_art_ids = {g.artifact_id for g in existing_grants}

        for art_id in candidate_ids:
            if art_id in existing_art_ids:
                continue
            rec = storage.get_artifact(art_id)
            if not rec or rec.availability != AvailabilityStatus.AVAILABLE or not rec.active_deliverable:
                continue
            if step.agent_type == AgentType.BROWSER:
                if upload_origin and rec.kind != ArtifactKind.EXTERNAL_OBJECT:
                    storage.issue_grant(
                        consumer_step=step.id,
                        consumer_agent=step.agent_type.value,
                        artifact_id=art_id,
                        delivery_mode="upload_handle",
                        allowed_operations=["read_local", "upload_to_origin"],
                        target_origin=upload_origin,
                    )
                elif rec.kind == ArtifactKind.TEXT and rec.byte_length <= MAX_INLINE_TEXT_BYTES:
                    storage.issue_grant(
                        consumer_step=step.id,
                        consumer_agent=step.agent_type.value,
                        artifact_id=art_id,
                        delivery_mode="inline_text",
                        allowed_operations=["read_local", "insert_text"],
                    )
                else:
                    storage.issue_grant(
                        consumer_step=step.id,
                        consumer_agent=step.agent_type.value,
                        artifact_id=art_id,
                        delivery_mode="staged_readonly_file",
                        allowed_operations=["read_local"],
                    )
            elif step.agent_type == AgentType.DESKTOP:
                storage.issue_grant(
                    consumer_step=step.id,
                    consumer_agent=step.agent_type.value,
                    artifact_id=art_id,
                    delivery_mode="staged_readonly_file",
                    allowed_operations=["read_local"],
                )

        materialized = storage.materialize_grants(step.id, attempt_dir)
        step.consumed_grants = [g.grant_id for g in materialized]
        serialized = [g.model_dump(mode="json") for g in materialized]
        state.input_grants[step.id] = serialized
        return serialized

    @staticmethod
    def export_verified_artifact(
        state: AgentState,
        artifact_id: str,
        destination_path: str | Path,
        *,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        storage = get_run_storage(state)
        if storage is None:
            raise ValueError("Run storage is unavailable without run_dir.")
        return storage.export_verified_artifact(
            artifact_id, destination_path, overwrite=overwrite
        )

    @staticmethod
    def build_query_plan_for_turn(
        state: AgentState,
        query_text: Optional[str] = None,
        *,
        control_proposal: Optional[Any] = None,
        contact_intent: Optional[str] = None,
        mode_hint: Optional[str] = None,
        target_predicates: Optional[List[str]] = None,
        explicit_entity_refs: Optional[List[str]] = None,
        required_slots: Optional[List[Any]] = None,
        allowed_context_kinds: Optional[List[str]] = None,
        temporal_filter: Optional[Any] = None,
        include_history: Optional[bool] = None,
        purpose: str = "planning",
    ) -> Optional[Any]:
        """Construct or preserve a typed MemoryQueryPlan across turns and replans."""
        principal = getattr(state, "memory_principal", None)
        if principal is None:
            return None
        from memory.models import MemoryTurnRequest
        from memory.query_planning import build_memory_query_plan

        base_plan = getattr(state, "active_memory_query_plan", None)
        is_replan = query_text is None and control_proposal is None and base_plan is not None
        return build_memory_query_plan(
            MemoryTurnRequest(
                principal=principal,
                task_id=state.session_id,
                turn_id=str(len(state.chat_history)),
                raw_user_text=query_text or "",
                current_objective=state.task.objective or "",
                control_proposal=control_proposal,
                requested_purpose=purpose,
                contact_access_intent=contact_intent,  # type: ignore[arg-type]
                retention_mode=(
                    "temporary"
                    if state.temporary_session
                    else getattr(state, "retention_mode", "normal")
                ),
                is_waiting_for_human=(state.status == AgentStatus.WAITING_FOR_HUMAN),
                is_replan=is_replan,
                base_query_plan=base_plan,
                mode_hint=mode_hint,  # type: ignore[arg-type]
                target_predicates=target_predicates,
                explicit_entity_refs=explicit_entity_refs,
                required_slots=required_slots,
                allowed_context_kinds=allowed_context_kinds,  # type: ignore[arg-type]
                temporal_filter=temporal_filter,
                include_history=include_history,
            )
        )

    @staticmethod
    def _bundle_matches_plan(
        svc: Any,
        existing_bundle: Any,
        existing_plan: Any,
        new_plan: Any,
    ) -> bool:
        """Return True only when existing_bundle matches the exact plan identity, purpose, and live scope generations."""
        try:
            p1 = getattr(existing_plan, "principal", None)
            p2 = getattr(new_plan, "principal", None)
            if p1 is None or p2 is None:
                return False
            if (
                p1.owner_id != p2.owner_id
                or p1.workspace_id != p2.workspace_id
                or bool(p1.include_personal_scope) != bool(p2.include_personal_scope)
                or p1.personal_workspace_id != p2.personal_workspace_id
                or bool(p1.is_guest) != bool(p2.is_guest)
                or bool(p1.temporary_session) != bool(p2.temporary_session)
                or p1.account_context != p2.account_context
            ):
                return False
            if (
                existing_plan.raw_user_query != new_plan.raw_user_query
                or existing_plan.lexical_query != new_plan.lexical_query
                or existing_plan.semantic_query != new_plan.semantic_query
                or existing_plan.semantic_mode != new_plan.semantic_mode
                or existing_plan.purpose != new_plan.purpose
                or existing_plan.contact_access_intent != new_plan.contact_access_intent
                or bool(existing_plan.history_requested) != bool(new_plan.history_requested)
                or existing_plan.temporal_filter != new_plan.temporal_filter
                or list(existing_plan.target_entities) != list(new_plan.target_entities)
                or list(existing_plan.target_predicates) != list(new_plan.target_predicates)
                or list(existing_plan.required_slots) != list(new_plan.required_slots)
                or list(existing_plan.allowed_context_kinds) != list(new_plan.allowed_context_kinds)
                or existing_plan.mode_hint != new_plan.mode_hint
            ):
                return False

            store = getattr(svc, "store", None)
            if store is None:
                return False
            scope_gens = getattr(existing_bundle, "scope_generations", None) or {}
            if scope_gens:
                for ws, (mut_g, del_g, search_g) in scope_gens.items():
                    cur = store.get_scope_state(p2.owner_id, ws)
                    if cur is None:
                        return False
                    if (
                        int(cur.mutation_generation) != int(mut_g)
                        or int(cur.deletion_generation) != int(del_g)
                        or int(cur.search_generation) != int(search_g)
                    ):
                        return False
                return True

            cur_primary = store.get_scope_state(p2.owner_id, existing_bundle.workspace_id)
            if cur_primary is None:
                return False
            return (
                int(cur_primary.mutation_generation) == int(existing_bundle.generation)
                and int(cur_primary.deletion_generation) == int(existing_bundle.deletion_generation)
            )
        except Exception:
            return False

    @staticmethod
    def refresh_memory_bundle(
        state: AgentState,
        query_text: Optional[str] = None,
        *,
        control_proposal: Optional[Any] = None,
        contact_intent: Optional[str] = None,
        mode_hint: Optional[str] = None,
        target_predicates: Optional[List[str]] = None,
        explicit_entity_refs: Optional[List[str]] = None,
        required_slots: Optional[List[Any]] = None,
        allowed_context_kinds: Optional[List[str]] = None,
        temporal_filter: Optional[Any] = None,
        include_history: Optional[bool] = None,
        purpose: str = "planning",
    ) -> Optional[Any]:
        """Refresh state's ephemeral memory bundle from MemoryService before planning or replanning."""
        svc = getattr(state, "memory_service", None)
        principal = getattr(state, "memory_principal", None)
        if svc is None or principal is None:
            return None
        from memory.models import RetrievalRequest

        plan = WorkerAdapter.build_query_plan_for_turn(
            state,
            query_text,
            control_proposal=control_proposal,
            contact_intent=contact_intent,
            mode_hint=mode_hint,
            target_predicates=target_predicates,
            explicit_entity_refs=explicit_entity_refs,
            required_slots=required_slots,
            allowed_context_kinds=allowed_context_kinds,
            temporal_filter=temporal_filter,
            include_history=include_history,
            purpose=purpose,
        )
        if plan is None:
            return None
        default_semantic_mode = getattr(svc, "semantic_default_mode", "disabled")
        if plan.semantic_mode == "disabled" and default_semantic_mode != "disabled":
            plan = plan.model_copy(update={"semantic_mode": default_semantic_mode})

        existing_bundle = getattr(state, "ephemeral_memory_bundle", None)
        existing_plan = getattr(state, "active_memory_query_plan", None)
        if (
            existing_bundle is not None
            and existing_plan is not None
            and not getattr(existing_bundle, "unavailable", False)
            and WorkerAdapter._bundle_matches_plan(svc, existing_bundle, existing_plan, plan)
        ):
            state.active_memory_query_plan = existing_plan
            state.memory_bundle_id = existing_bundle.bundle_id
            state.memory_generation = existing_bundle.generation
            state.memory_deletion_generation = existing_bundle.deletion_generation
            return existing_bundle

        bundle = svc.retrieve(
            RetrievalRequest(
                principal=plan.principal,
                task_id=plan.task_id,
                turn_id=plan.turn_id,
                purpose=plan.purpose,
                explicit_entity_refs=list(plan.target_entities),
                target_predicates=list(plan.target_predicates),
                topic_query=plan.raw_user_query,
                raw_user_query=plan.raw_user_query,
                lexical_query=plan.lexical_query,
                semantic_query=plan.semantic_query,
                required_slots=list(plan.required_slots),
                allowed_context_kinds=list(plan.allowed_context_kinds),
                contact_access_intent=plan.contact_access_intent,
                include_history=plan.history_requested,
                temporal_filter=plan.temporal_filter,
                mode_hint=plan.mode_hint,
                semantic_mode=plan.semantic_mode,
                query_plan=plan,
            )
        )
        state.active_memory_query_plan = bundle.query_plan or plan
        state.ephemeral_memory_bundle = bundle
        state.memory_bundle_id = bundle.bundle_id
        state.memory_generation = bundle.generation
        state.memory_deletion_generation = bundle.deletion_generation
        state.memory_dependencies = [f"{mid}:{rev}" for mid, rev in bundle.dependency_ids]
        return bundle

    @staticmethod
    def prepare_step_memory_grant(step: TaskStep, state: AgentState) -> Optional[Any]:
        """Issue and materialize a purpose-scoped non-persistent StepMemoryGrant when requested."""
        svc = getattr(state, "memory_service", None)
        principal = getattr(state, "memory_principal", None)
        if (
            svc is None
            or principal is None
            or not step.requested_memory_refs
            or state.temporary_session
            or state.retention_mode == "temporary"
        ):
            step.memory_grant_id = None
            state.ephemeral_step_contexts.pop(step.id, None)
            return None

        from memory.models import ExecutionGrantScope, StepMemoryRequest

        grant = svc.issue_grant(
            StepMemoryRequest(
                principal=principal,
                task_id=state.session_id,
                step_id=step.id,
                plan_generation=state.plan_generation,
                purpose=step.memory_purpose or "task_execution",
                memory_refs=list(step.requested_memory_refs),
                allowed_fields=list(step.allowed_memory_fields),
                target_account=step.target_account,
                target_origin=step.target_origin,
            )
        )
        ephemeral = svc.resolve_grant(
            grant.grant_id,
            ExecutionGrantScope(
                owner_id=principal.owner_id,
                workspace_id=principal.workspace_id,
                task_id=state.session_id,
                step_id=step.id,
                plan_generation=state.plan_generation,
                current_account=step.target_account,
                current_origin=step.target_origin,
            ),
        )
        step.memory_grant_id = grant.grant_id
        state.ephemeral_step_contexts[step.id] = ephemeral
        if state.retention_context is not None and ephemeral.contact_values:
            existing = list(getattr(state.retention_context, "ephemeral_sensitive_values", ()) or ())
            for cv in ephemeral.contact_values:
                val = str(cv.get("value") or "")
                if val and len(val) >= 3 and val not in existing:
                    existing.append(val)
            state.retention_context.ephemeral_sensitive_values = tuple(existing)
        return ephemeral

    @staticmethod
    def revalidate_step_memory_grant(
        step: TaskStep,
        state: AgentState,
        *,
        operation: str = "",
        target_url: str = "",
        target_origin: Optional[str] = None,
        target_account: Optional[str] = None,
    ) -> Optional[Any]:
        """Revalidate active step memory grant at dispatch or tool boundary."""
        if not step.memory_grant_id:
            return None
        svc = getattr(state, "memory_service", None)
        principal = getattr(state, "memory_principal", None)
        if svc is None or principal is None:
            raise ValueError("MemoryService unavailable for active memory grant verification.")
        from memory.models import ExecutionGrantScope

        if target_url:
            origin = _origin_from_url(target_url) or target_url
        else:
            origin = target_origin or step.target_origin
        eff_plan_gen = (
            step.plan_generation
            if step.status == TaskStepStatus.COMPLETED
            else state.plan_generation
        )
        return svc.resolve_grant(
            step.memory_grant_id,
            ExecutionGrantScope(
                owner_id=principal.owner_id,
                workspace_id=principal.workspace_id,
                task_id=state.session_id,
                step_id=step.id,
                plan_generation=eff_plan_gen,
                current_account=target_account or step.target_account,
                current_origin=origin,
            ),
        )

    @staticmethod
    def build_retrieved_memory_inputs_for_step(step: TaskStep, state: AgentState) -> str:
        """Render attributed retrieved memory inputs strictly for authorized step synthesis."""
        ephemeral = (state.ephemeral_step_contexts or {}).get(step.id)
        if ephemeral is None:
            return ""
        lines: List[str] = []
        for pref in getattr(ephemeral, "preferences", None) or []:
            lines.append(
                f"- [{pref.memory_id} rev={pref.revision} | {pref.source_class}] {pref.rendered_claim}"
            )
        for fact in getattr(ephemeral, "facts", None) or []:
            lines.append(
                f"- [{fact.memory_id} rev={fact.revision} | {fact.source_class} | {fact.lifecycle}] {fact.rendered_claim}"
            )
        for cv in getattr(ephemeral, "contact_values", None) or []:
            lines.append(
                f"- [{cv['memory_id']}] {cv.get('subject_name', '')} ({cv.get('predicate', '')}): {cv.get('value', '')}"
            )
        return "\n".join(lines)

    @staticmethod
    def release_step_grants(step: TaskStep, state: AgentState) -> None:
        state.ephemeral_step_contexts.pop(step.id, None)
        storage = get_run_storage(state)
        if storage is not None:
            storage.release_grants(step.id)

    @staticmethod
    def build_task_kwargs(
        step: TaskStep,
        description: str,
        state: AgentState,
        worker_agent: Any,
    ) -> Dict[str, Any]:
        instructions: List[str] = []
        constraints: List[str] = list(step.constraints)

        handoff_text = WorkerAdapter._build_upstream_handoff(step, state)
        if handoff_text:
            instructions.append(handoff_text)

        if step.human_approvals:
            latest = step.human_approvals[-1]
            reason = latest.get("reason", "")
            message = latest.get("message", "")
            decision = latest.get("decision", "APPROVE")
            instructions.append(
                f"HUMAN {decision} RECEIVED for previous pause ('{reason}'): {message}. "
                "Proceed from the current browser/desktop state and do not repeat the same human prompt unless a new blocker occurs."
            )

        if step.retry_feedback:
            retry_note = f"CORRECTION FROM PREVIOUS ATTEMPT: {step.retry_feedback[-1]}. Address this specifically before finishing."
            if step.agent_type == AgentType.DESKTOP:
                retry_note += " If a previous attempt already created the target folder or moved some files out of artifacts\\, check destination paths with Test-Path before re-moving source artifacts."
            instructions.append(retry_note)

        grants = state.input_grants.get(step.id, [])
        staged_paths = [
            g["staged_path"]
            for g in grants
            if isinstance(g, dict) and g.get("staged_path")
        ]
        if staged_paths:
            instructions.append(
                "Approved read-only staged input files for this step (use these exact local paths): "
                + ", ".join(staged_paths)
            )
        elif state.artifact_registry:
            paths = ", ".join(
                f"{alias}={path}" for alias, path in state.artifact_registry.items()
            )
            instructions.append(
                "Use these exact run-scoped artifact paths when reading or verifying files; do not substitute a default folder: "
                + paths
            )

        instructions.extend(item for item in step.instructions if item)

        if step.agent_type == AgentType.BROWSER:
            text_grant_ids = [
                f"{g['artifact_id']} ({g['display_name']})"
                for g in grants
                if isinstance(g, dict) and g.get("delivery_mode") == "inline_text"
            ]
            upload_grant_ids = [
                f"{g['grant_id']} -> {g.get('target_origin')} ({g['display_name']})"
                for g in grants
                if isinstance(g, dict) and g.get("delivery_mode") == "upload_handle"
            ]
            if text_grant_ids:
                instructions.append(
                    "Authorized exact text source_id(s) available for input/insert_text: "
                    + ", ".join(text_grant_ids)
                )
            if upload_grant_ids:
                instructions.append(
                    "Authorized upload_handle(s) for upload_file: "
                    + ", ".join(upload_grant_ids)
                )
            constraints.append(
                "Operate strictly inside the web browser. Do NOT perform desktop OS tasks (Notepad, Explorer, etc.); downstream steps handle desktop actions."
            )
            instructions.append(
                "Navigate to the target URL and inspect the loaded page before requesting login help (the persistent profile may already be signed in). "
                "For OPTIONAL sign-in popups/modals/banners on public tasks that do not need an account, dismiss them (Escape, Close, Not now, Continue as guest) and continue — do NOT ask the user to log in. "
                "Only set needs_human=true when login is MANDATORY for the task (email, private GitHub/repos, personalized or account-only data/actions, or a hard auth wall with no guest access), or for 2FA/CAPTCHA/confirmation gates. "
                "Never ask for passwords, OTPs, or 2FA codes in chat; ask the user to sign in directly in the open Chrome window and click Done."
            )
        elif step.agent_type == AgentType.DESKTOP:
            constraints.append(
                "Operate strictly on the Windows desktop and local filesystem using the provided content and paths."
            )
            contract_paths = WorkerAdapter._upstream_contract_paths(step, state)
            if contract_paths:
                instructions.append(
                    "AUTHORITATIVE UPSTREAM DATA CONTRACT: read the following Browser result artifact(s) before "
                    "writing any output: " + ", ".join(contract_paths) + ". Copy the records and field values "
                    "exactly from the contract. Do not invent, enrich, normalize, or substitute names, locations, "
                    "IDs, dates, or numbers. For tabular output, preserve the exact source headers and rows. If "
                    "the contract does not contain the required records, stop and report insufficient upstream data "
                    "instead of guessing."
                )

        expected_outcome = step.expected_outcome.strip() or description
        task_context = dict(state.shared_workspace)
        task_context["requires_gui"] = step.requires_gui
        task_context["operation_key"] = step.operation_key
        if step.agent_type == AgentType.BROWSER and step.id in (state.active_browser_readers or []):
            task_context["isolated_session"] = True
        if step.attempt_dir:
            task_context["attempt_dir"] = step.attempt_dir
        if step.contract is not None and flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True):
            task_context["execution_contract"] = step.contract.model_dump(mode="json")
        if flag_enabled("ATLAS_PERSISTENT_RECOVERY_ENABLED", True) and step.operation_key:
            prior_rec = (state.recovery_state or {}).get(step.operation_key)
            if isinstance(prior_rec, dict) and prior_rec:
                task_context["prior_recovery_state"] = dict(prior_rec)
                if isinstance(prior_rec.get("collection_state"), dict):
                    task_context["prior_collection_state"] = dict(prior_rec["collection_state"])
        if flag_enabled("ATLAS_RECONCILE_WRITES_ENABLED", True):
            ledger = ActionOutcomeLedger(
                Path(state.run_dir) / "action_ledger.json" if state.run_dir else None
            )
            if state.action_outcomes:
                ledger.upsert_many(state.action_outcomes)
            pending_rec = ledger.pending_reconciliations(operation_key=step.operation_key)
            if pending_rec:
                task_context["pending_reconciliations"] = [
                    rec.model_dump(mode="json") for rec in pending_rec
                ]
                instructions.insert(
                    0,
                    "RECONCILIATION REQUIRED BEFORE RETRY: A previous write/save attempt on this operation timed out or had an uncertain outcome. "
                    "Inspect or reopen the target object first to confirm whether the change already persisted before performing any mutation.",
                )
            halted = ledger.halted_objects()
            if halted:
                task_context["halted_objects"] = sorted(halted)
        if grants:
            task_context["input_grants"] = grants
            text_grants = {
                str(g["artifact_id"]): {
                    "text": g["inline_text"],
                    "display_name": g.get("display_name", ""),
                    "grant_id": g["grant_id"],
                }
                for g in grants
                if isinstance(g, dict) and g.get("delivery_mode") == "inline_text" and isinstance(g.get("inline_text"), str)
            }
            if text_grants:
                task_context["text_grants"] = text_grants
            upload_handles = {
                str(g["grant_id"]): g
                for g in grants
                if isinstance(g, dict) and g.get("delivery_mode") == "upload_handle"
            }
            if upload_handles:
                task_context["upload_handles"] = upload_handles
        ephemeral_mem = (state.ephemeral_step_contexts or {}).get(step.id)
        if ephemeral_mem is not None and step.memory_grant_id:
            task_context["memory_grant_id"] = step.memory_grant_id
            text_grants = dict(task_context.get("text_grants") or {})
            for cv in getattr(ephemeral_mem, "contact_values", None) or []:
                src_key = f"mem:{cv['memory_id']}"
                text_grants[src_key] = {
                    "text": cv["value"],
                    "display_name": f"{cv.get('subject_name', '')} {cv.get('predicate', '')}".strip(),
                    "grant_id": step.memory_grant_id,
                    "ephemeral_memory": True,
                }
            step_mem_payload = ephemeral_mem.model_dump(mode="json")
            if text_grants:
                step_mem_payload["text_grants"] = {
                    f"mem:{cv['memory_id']}": cv["value"]
                    for cv in (getattr(ephemeral_mem, "contact_values", None) or [])
                }
            task_context["ephemeral_step_context"] = step_mem_payload
            task_context["memory_grant_recheck"] = (
                lambda *, operation="", target_url="", target_origin=None, target_account=None, _step=step, _state=state: (
                    WorkerAdapter.revalidate_step_memory_grant(
                        _step,
                        _state,
                        operation=operation,
                        target_url=target_url,
                        target_origin=target_origin,
                        target_account=target_account,
                    )
                )
            )
            mem_lines: List[str] = [
                f"EPHEMERAL AUTHORIZED MEMORY GRANT ({step.memory_grant_id}) for purpose '{ephemeral_mem.purpose}':"
            ]
            for fact in (ephemeral_mem.preferences or []) + (ephemeral_mem.facts or []):
                mem_lines.append(f"  - [{fact.memory_id} rev={fact.revision}] {fact.rendered_claim}")
            for cv in ephemeral_mem.contact_values or []:
                mem_lines.append(
                    f"  - [{cv['memory_id']}] {cv.get('subject_name', '')} {cv.get('predicate', '')} -> {cv.get('value', '')} "
                    f"(source_id='mem:{cv['memory_id']}')"
                )
            instructions.append("\n".join(mem_lines))

        candidate_kwargs: Dict[str, Any] = {
            "instructions": instructions,
            "constraints": constraints,
            "expected_outcome": expected_outcome,
            "context": task_context,
        }
        budget = _build_worker_budget(step.agent_type, state, worker_agent, step=step)
        if budget is not None:
            candidate_kwargs["budget"] = budget

        return WorkerAdapter._filter_supported_kwargs(worker_agent, candidate_kwargs)

    @staticmethod
    def _upstream_contract_paths(step: TaskStep, state: AgentState) -> List[str]:
        step_map = {item.id: item for item in state.plan}
        paths: List[str] = []
        for dependency_id in step.dependencies:
            dependency = step_map.get(dependency_id)
            if not dependency:
                continue
            for alias, path in dependency.produced_artifacts.items():
                if "browser_result" in alias.casefold() or path.casefold().endswith("_browser_result.json"):
                    if path not in paths:
                        paths.append(path)
        return paths

    @staticmethod
    def _filter_supported_kwargs(worker_agent: Any, candidate_kwargs: Dict[str, Any]) -> Dict[str, Any]:
        fn = getattr(worker_agent, "execute_task", None)
        if fn is None:
            return candidate_kwargs
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return candidate_kwargs
            return {k: v for k, v in candidate_kwargs.items() if k in params}
        except (TypeError, ValueError):
            return {"context": candidate_kwargs.get("context", {})}

    @staticmethod
    def _read_text_artifact_preview(
        path_str: str, max_bytes: int = 16384, max_chars: int = 3000
    ) -> str:
        """Read a small bounded UTF-8 text deliverable for downstream MAIN synthesis."""
        path = Path(path_str)
        if path.suffix.lower() not in _TEXT_EXTENSIONS or not path.is_file():
            return ""
        try:
            size = path.stat().st_size
            if size > max_bytes:
                with path.open("rb") as stream:
                    head = stream.read(max_bytes // 2)
                    stream.seek(max(0, size - max_bytes // 2))
                    tail = stream.read(max_bytes // 2)
                return (head.decode("utf-8", errors="replace")[:max_chars // 2]
                        + "\n...[middle omitted from source file]...\n"
                        + tail.decode("utf-8", errors="replace")[-max_chars // 2:])
            return path.read_text(encoding="utf-8-sig", errors="replace").strip()[:max_chars]
        except OSError:
            return ""

    @staticmethod
    def _build_upstream_handoff(step: TaskStep, state: AgentState) -> str:
        if not step.dependencies and not state.artifact_registry:
            return ""

        is_main_consumer = step.agent_type == AgentType.MAIN
        step_map = {s.id: s for s in state.plan}
        sections: List[str] = []
        for dep_id in step.dependencies:
            dep = step_map.get(dep_id)
            if not dep:
                continue
            body_parts: List[str] = []
            if dep.answer:
                body_parts.append(dep.answer.strip())
            elif dep.result_summary:
                body_parts.append(dep.result_summary.strip())

            if (
                dep.answer
                and dep.result_summary
                and dep.result_summary.strip() not in dep.answer
            ):
                body_parts.append(
                    dep.result_summary.strip()
                    if is_main_consumer
                    else f"Evaluated summary: {dep.result_summary.strip()}"
                )

            if dep.worker_report and dep.worker_report.deliverable_contents:
                for fname, content in dep.worker_report.deliverable_contents.items():
                    if fname == "browser_result.json":
                        content = compact_browser_contract(content)
                    if content and content not in "\n".join(body_parts):
                        body_parts.append(f"[Deliverable {fname}]\n{content}")

            if (
                is_main_consumer
                and dep.worker_report
                and dep.worker_report.evidence
                and len("\n".join(body_parts)) < 400
            ):
                ev_lines = "\n".join(f"- {item}" for item in dep.worker_report.evidence[:5])
                if ev_lines:
                    body_parts.append(f"[Evidence]\n{ev_lines[:1500]}")

            if is_main_consumer:
                candidate_paths = list(dep.produced_artifacts.values()) + paths_in_text(
                    "\n".join(body_parts)
                )
                seen_paths: set[str] = set()
                previews_added = 0
                for raw_path in candidate_paths:
                    if not raw_path or raw_path in seen_paths or previews_added >= 2:
                        continue
                    seen_paths.add(raw_path)
                    preview = WorkerAdapter._read_text_artifact_preview(raw_path)
                    if preview and preview not in "\n".join(body_parts):
                        body_parts.append(f"[File {Path(raw_path).name}]\n{preview}")
                        previews_added += 1

            if dep.produced_artifacts:
                paths_str = ", ".join(f"{k}={v}" for k, v in dep.produced_artifacts.items())
                body_parts.append(f"Artifact paths: {paths_str}")

            if body_parts:
                sections.append(f"--- Output from {dep.id} ({dep.description}) ---\n" + "\n\n".join(body_parts))

        if not sections:
            return ""

        combined = "\n\n".join(sections)
        if state.artifact_registry:
            registry = "\n".join(
                f"- {alias}: {path}" for alias, path in state.artifact_registry.items()
            )
            combined += f"\n\n[Run artifact registry]\n{registry}"
        if len(combined) <= _INLINE_HANDOFF_LIMIT or (is_main_consumer and len(combined) <= 32000):
            return "Upstream task data:\n" + combined

        run_dir = Path(state.run_dir) if state.run_dir else ensure_session_run_dir(state.session_id)
        handoff_dir = run_dir / "handoffs"
        handoff_dir.mkdir(parents=True, exist_ok=True)
        handoff_path = handoff_dir / f"{step.id}_input.txt"
        handoff_path.write_text(combined, encoding="utf-8")
        state.artifact_registry[f"{step.id}:upstream_handoff"] = str(handoff_path)

        preview = combined[:_INLINE_HANDOFF_LIMIT // 2] + "\n...[middle omitted]...\n" + combined[-_INLINE_HANDOFF_LIMIT // 2:]
        if is_main_consumer:
            return (
                "INSUFFICIENT_UPSTREAM_DATA: Main reasoning input exceeds the inline limit. "
                f"A scoped extraction step must first supply the required facts from `{handoff_path}`. "
                "Do not infer facts from this partial preview.\n" + preview
            )
        return (
            f"Upstream task data (full UTF-8 text also saved at `{handoff_path}`):\n"
            f"{preview}\n...[truncated in prompt; read `{handoff_path}` if full text is needed]"
        )

    @staticmethod
    def extract_report(step: TaskStep, result: Any) -> WorkerReport:
        raw_status = _enum_str(getattr(result, "status", None)) or "FAILED"
        if raw_status in {"FAILED", "BLOCKED", "CANCELLED"}:
            status = raw_status
        elif raw_status == "WAITING_FOR_HUMAN":
            status = "WAITING_FOR_HUMAN"
        elif raw_status == "COMPLETED":
            status = "COMPLETED"
        else:
            status = "FAILED"

        summary = getattr(result, "summary", None)
        summary = summary if isinstance(summary, str) else ""

        answer = getattr(result, "answer", None)
        answer = answer if isinstance(answer, str) else ""

        outcome = getattr(result, "outcome", None)
        objective_achieved = None
        verification_level = None
        evidence: List[str] = []
        unmet_conditions: List[str] = []
        if outcome is not None:
            achieved_val = getattr(outcome, "objective_achieved", None)
            if isinstance(achieved_val, bool):
                objective_achieved = achieved_val
            verification_level = _enum_str(getattr(outcome, "verification_level", None))
            raw_ev = getattr(outcome, "evidence", None)
            if isinstance(raw_ev, list):
                evidence = [str(item) for item in raw_ev if isinstance(item, (str, int, float))]
            raw_unmet = getattr(outcome, "unmet_conditions", None)
            if isinstance(raw_unmet, list):
                unmet_conditions = [str(item) for item in raw_unmet if isinstance(item, (str, int, float))]

        errors: List[str] = []
        retriable = True
        raw_errors = getattr(result, "errors", None)
        if isinstance(raw_errors, list):
            retriable_flags: List[bool] = []
            for err in raw_errors:
                if isinstance(err, str):
                    if err and err not in errors:
                        errors.append(err)
                    continue
                msg = getattr(err, "message", None)
                err_type = _enum_str(getattr(err, "type", None)) or "ERROR"
                if isinstance(msg, str) and msg:
                    entry = f"{err_type}: {_compact_error(msg)}"
                    if entry not in errors:
                        errors.append(entry)
                flag = getattr(err, "is_retriable", None)
                if isinstance(flag, bool):
                    retriable_flags.append(flag)
            if retriable_flags:
                retriable = any(retriable_flags)

        meta = getattr(result, "execution_metadata", None)
        trace_path: Optional[str] = None
        metadata_dict: Dict[str, Any] = {}
        if meta is not None:
            tp = getattr(meta, "trace_path", None)
            if isinstance(tp, str) and tp:
                trace_path = tp
            for field in ("total_actions", "llm_calls", "total_time_seconds", "replans", "human_interventions"):
                val = getattr(meta, field, None)
                if isinstance(val, (int, float)):
                    metadata_dict[field] = val
            for struct_field in ("recovery_state", "collection_state", "coverage_summary"):
                sval = getattr(meta, struct_field, None)
                if isinstance(sval, dict) and sval:
                    metadata_dict[struct_field] = sval
            outcomes_val = getattr(meta, "action_outcomes", None)
            if isinstance(outcomes_val, list) and outcomes_val:
                metadata_dict["action_outcomes"] = outcomes_val

        artifacts_map: Dict[str, str] = {}
        deliverable_contents: Dict[str, str] = {}
        raw_artifacts = getattr(result, "artifacts", None)
        if isinstance(raw_artifacts, list):
            for idx, item in enumerate(raw_artifacts):
                path_val = getattr(item, "path", None)
                if not isinstance(path_val, str) or not path_val:
                    continue
                path_obj = Path(path_val)
                if (
                    path_obj.name.lower() == "trace.jsonl"
                    or (path_obj.name.lower().startswith("run_") and path_obj.suffix.lower() == ".jsonl")
                ) and not trace_path:
                    trace_path = path_val
                if _is_plumbing_artifact(path_val):
                    continue

                explicit_alias = getattr(item, "alias", None)
                desc = getattr(item, "description", None)
                if isinstance(explicit_alias, str) and explicit_alias:
                    alias = explicit_alias
                elif path_obj.name.lower() == "report.md":
                    alias = f"{step.id}:report"
                elif isinstance(desc, str) and desc and desc != "Browser run artifact":
                    alias = f"{step.id}:{desc}"
                else:
                    alias = f"{step.id}:{path_obj.name or f'artifact_{idx}'}"

                while alias in artifacts_map:
                    alias = f"{alias}_{idx}"
                artifacts_map[alias] = path_val

                if (
                    len(deliverable_contents) < 3
                    and path_obj.suffix.lower() in _TEXT_EXTENSIONS
                    and path_obj.is_file()
                ):
                    try:
                        text = path_obj.read_text(encoding="utf-8", errors="replace").strip()
                        if text:
                            deliverable_contents[path_obj.name] = text[:_MAX_DELIVERABLE_CHARS]
                    except OSError:
                        pass

        human_reason = ""
        human_prompt = ""
        human_context: Dict[str, Any] = {}
        if status == "WAITING_FOR_HUMAN":
            extracted = WorkerAdapter._extract_human_from_trace(trace_path)
            human_reason = extracted.get("reason") or summary or "Worker requested human intervention."
            human_prompt = extracted.get("prompt") or human_reason
            human_context = extracted.get("context") or {}

        report = WorkerReport(
            status=status,
            objective_achieved=objective_achieved,
            verification_level=verification_level,
            summary=summary,
            answer=answer,
            evidence=evidence,
            unmet_conditions=unmet_conditions,
            errors=errors,
            retriable=retriable,
            artifacts=artifacts_map,
            deliverable_contents=deliverable_contents,
            trace_path=trace_path,
            human_reason=human_reason,
            human_prompt=human_prompt,
            human_context=human_context,
            metadata=metadata_dict,
        )
        return report

    @staticmethod
    def persist_browser_result(state: AgentState, step: TaskStep, report: WorkerReport) -> WorkerReport:
        if step.agent_type != AgentType.BROWSER:
            return report
        try:
            path = persist_browser_contract(state, step, report)
        except OSError as exc:
            report.errors.append(f"BROWSER_CONTRACT_WRITE_ERROR: {exc}")
            report.objective_achieved = False
            report.retriable = False
            return report
        if path:
            alias = f"{step.id}:browser_result"
            report.artifacts[alias] = path
            try:
                report.deliverable_contents["browser_result.json"] = Path(path).read_text(
                    encoding="utf-8"
                )[:_MAX_DELIVERABLE_CHARS]
            except OSError:
                pass
        return report

    @staticmethod
    def _extract_human_from_trace(trace_path: Optional[str]) -> Dict[str, Any]:
        if not trace_path:
            return {}
        path = Path(trace_path)
        if not path.is_file():
            return {}
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return {}

        pending_status_reason: Optional[str] = None
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            phase = event.get("phase")
            ev_name = event.get("event")
            data = event.get("data") or {}

            if phase == "STATE" and ev_name == "human_intervention":
                hi = data.get("human_intervention") or {}
                return {
                    "reason": str(hi.get("reason") or ""),
                    "prompt": str(hi.get("prompt") or hi.get("reason") or ""),
                    "context": hi.get("context") if isinstance(hi.get("context"), dict) else {},
                }

            if pending_status_reason is None and phase == "STATE" and ev_name == "status_changed" and data.get("status") == "WAITING_FOR_HUMAN":
                pending_status_reason = str(data.get("reason") or "")

            if pending_status_reason is not None and phase == "OBSERVATION":
                obs = data.get("observation") if isinstance(data.get("observation"), dict) else data
                shot = obs.get("screenshot_path")
                ctx: Dict[str, Any] = {"screenshot_path": shot} if isinstance(shot, str) and shot else {}
                return {"reason": pending_status_reason, "prompt": pending_status_reason, "context": ctx}

        if pending_status_reason is not None:
            return {"reason": pending_status_reason, "prompt": pending_status_reason, "context": {}}

        return {}

    _MEMORY_SAVE_NEGATED_RE = re.compile(
        r"\b(?:don['’]?t|do not|never|avoid)\s+(?:remember|save|store|keep)\b",
        re.IGNORECASE,
    )
    _MEMORY_SAVE_EXPLICIT_RE = re.compile(
        r"(?:"
        r"\b(?:save|store|keep|put|add|record)\b.{0,60}\b(?:in|to|into)\s+(?:your|the|my|atlas['’]?s?)?\s*memor(?:y|ies)\b"
        r"|\b(?:extract|read|pull|get|take)\b.{0,90}\b(?:and|then)\s+(?:remember|memorize|save|store)\b.{0,45}\b(?:in|to|into)?\s*(?:your|the|my)?\s*memor(?:y|ies)?\b"
        r"|\b(?:remember|memorize)\b.{0,50}\b(?:from|about\s+me|what\s+you\s+(?:find|read|extract|learned))\b"
        r")",
        re.IGNORECASE | re.DOTALL,
    )
    _ATTACHED_FILES_BLOCK_RE = re.compile(r"\n+Attached files:\s*\n(?:- .*(?:\n|$))+", re.IGNORECASE)
    _EXTERNAL_TASK_WITH_MEMORY_RE = re.compile(
        r"\b(?:extract|read|open|browse|search|find|check|summarize|fetch|download|scrape|crawl|"
        r"compile|analyze|inspect\s+(?:the\s+)?(?:file|doc|cv|resume|pdf|page|site)|"
        r"draft|write|send|compose|fill|submit|upload|run)\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _strip_attached_files_block(text: str) -> str:
        return WorkerAdapter._ATTACHED_FILES_BLOCK_RE.sub("", text or "").strip()

    @staticmethod
    def has_explicit_memory_save_intent(objective: str) -> bool:
        """True only when user explicitly requested saving/remembering extracted info into memory."""
        clean = WorkerAdapter._strip_attached_files_block(objective)
        if not clean or WorkerAdapter._MEMORY_SAVE_NEGATED_RE.search(clean):
            return False
        return bool(WorkerAdapter._MEMORY_SAVE_EXPLICIT_RE.search(clean))

    @staticmethod
    def has_memory_task_execution_cue(user_message: str) -> bool:
        """True only when a message with attachments or save-intent also requests executing a task."""
        msg = user_message or ""
        if "\nAttached files:\n" in msg:
            return True
        if not WorkerAdapter.has_explicit_memory_save_intent(msg):
            return False
        clean = WorkerAdapter._strip_attached_files_block(msg)
        return bool(WorkerAdapter._EXTERNAL_TASK_WITH_MEMORY_RE.search(clean))

    @staticmethod
    def format_memory_capture_reply(svc: Any, principal: Any, cap_receipt: Any) -> str:
        """Build an accurate user-facing confirmation or rejection summary from a MutationReceipt."""
        changed_ids = (
            set(getattr(cap_receipt, "saved_ids", None) or [])
            | set(getattr(cap_receipt, "updated_ids", None) or [])
            | set(getattr(cap_receipt, "corroborated_ids", None) or [])
        )
        rejected = list(getattr(cap_receipt, "rejected_codes", None) or [])
        clarifications = list(getattr(cap_receipt, "clarifications", None) or [])
        status = getattr(cap_receipt, "status", "noop")
        if changed_ids and svc is not None and principal is not None:
            from memory.models import InspectRequest

            page = svc.inspect(InspectRequest(principal=principal, limit=50))
            saved_labels = [
                f"{it.display_value} ({it.predicate or it.kind})"
                for it in page.items
                if it.memory_id in changed_ids
            ]
            summary_items = ", ".join(saved_labels) if saved_labels else f"{len(changed_ids)} item(s)"
            reply = f"Remembered in personal memory: {summary_items}."
            if rejected:
                reply += f" (Skipped: {', '.join(rejected)}.)"
            return reply
        if clarifications:
            return " ".join(clarifications)
        if rejected or status in {"rejected", "unavailable"}:
            reasons = ", ".join(rejected) or str(status)
            return f"I could not save those details to memory ({reasons})."
        return "Noted — no new personal memory changes were needed."

    @staticmethod
    def _collect_task_extraction_text(state: AgentState) -> str:
        parts: List[str] = []
        seen: set[str] = set()

        def _add_block(label: str, body: str) -> None:
            cleaned = (body or "").strip()
            if not cleaned:
                return
            sig = cleaned[:300]
            if sig in seen:
                return
            seen.add(sig)
            parts.append(f"[{label}]\n{cleaned}")

        # Attached document text gives verbatim substrings for quote_span faithfulness.
        attached_section_match = re.search(
            r"\n+Attached files:\s*\n((?:- .*(?:\n|$))+)", state.task.objective or "", re.IGNORECASE
        )
        if attached_section_match:
            for line in attached_section_match.group(1).splitlines():
                raw_path = line.lstrip("- ").strip()
                if not raw_path:
                    continue
                p = Path(raw_path)
                if not p.is_file():
                    continue
                ext = p.suffix.lower()
                try:
                    if ext == ".pdf":
                        txt = extract_pdf_text(p, max_chars=9000)
                        _add_block(f"Attached document: {p.name}", txt)
                    elif ext in {".txt", ".md", ".csv", ".json", ".log"} and p.stat().st_size <= 262144:
                        txt = p.read_text(encoding="utf-8", errors="replace")[:9000]
                        _add_block(f"Attached document: {p.name}", txt)
                except OSError:
                    continue

        for step in state.plan:
            if step.status != TaskStepStatus.COMPLETED:
                continue
            if step.answer:
                _add_block(f"Extracted summary ({step.id})", step.answer[:5000])
            if step.worker_report and step.worker_report.deliverable_contents:
                for name, content in step.worker_report.deliverable_contents.items():
                    if name in _PLUMBING_FILENAMES or name == "browser_result.json":
                        continue
                    _add_block(f"Deliverable {name} ({step.id})", str(content)[:4000])
            if step.result_summary and step.result_summary not in (step.answer or ""):
                _add_block(f"Step summary ({step.id})", step.result_summary[:1500])

        combined = "\n\n".join(parts).strip()
        return combined[:14000]

    @staticmethod
    def commit_explicit_task_memory_if_requested(state: AgentState) -> Optional[Dict[str, Any]]:
        """Commit extracted task/document facts when explicitly requested by the user."""
        if not WorkerAdapter.has_explicit_memory_save_intent(state.task.objective):
            return None

        svc = getattr(state, "memory_service", None)
        principal = getattr(state, "memory_principal", None)
        if svc is None or principal is None:
            return {
                "requested": True,
                "status": "unavailable",
                "saved_count": 0,
                "updated_count": 0,
                "corroborated_count": 0,
                "total_committed": 0,
                "rejected_codes": ["memory_service_unavailable"],
            }
        if (
            state.temporary_session
            or state.retention_mode in {"no_save", "temporary"}
            or getattr(principal, "is_guest", False)
        ):
            return {
                "requested": True,
                "status": "skipped",
                "saved_count": 0,
                "updated_count": 0,
                "corroborated_count": 0,
                "total_committed": 0,
                "rejected_codes": ["no_save_or_temporary_active"],
            }

        completed = [s for s in state.plan if s.status == TaskStepStatus.COMPLETED]
        if not completed:
            return None

        clean_obj = WorkerAdapter._strip_attached_files_block(state.task.objective)
        ledger = state.shared_workspace.setdefault("_memory_task_capture_ledger", {})
        turn_key = f"{len(state.chat_history)}:{clean_obj[:120]}"
        if isinstance(ledger, dict) and turn_key in ledger:
            return ledger[turn_key]

        source_text = WorkerAdapter._collect_task_extraction_text(state)
        if not source_text:
            return {
                "requested": True,
                "status": "noop",
                "saved_count": 0,
                "updated_count": 0,
                "corroborated_count": 0,
                "total_committed": 0,
                "rejected_codes": ["no_extracted_content"],
            }

        from memory.models import CaptureRequest, ChatMessageContext, InspectRequest

        turn_num = len(state.chat_history)
        hint_turn = ChatMessageContext(
            role="user",
            content=(
                f"{clean_obj}\n"
                "[Instruction: Extract factual details about the user ('self') and capture them cleanly. "
                "Use canonical predicates (person.name, employment.organization, employment.role, employment.state, "
                "location.residence_city, location.birth_city, contact.email, contact.phone) and put other useful "
                "education/skills/experience/project details into proposed_notes (subject_ref='self', capture_mode='explicit') "
                "without embedding raw email/phone strings inside proposed_notes.]"
            ),
        )
        receipt = svc.capture(
            CaptureRequest(
                principal=principal,
                operation_id=f"docsave_op_{state.session_id}_{turn_num}",
                source_event_id=f"docsave_evt_{state.session_id}_{turn_num}",
                conversation_id=state.session_id,
                message_pos=-1,
                source_text=source_text,
                recent_turns=[hint_turn],
                source_time=svc.clock(),
                retention_mode=state.retention_mode if state.retention_mode in {"normal", "no_save", "temporary"} else "normal",
            )
        )
        receipt_dict = receipt.model_dump(mode="json") if hasattr(receipt, "model_dump") else {}
        if receipt_dict and receipt_dict not in state.memory_receipts:
            state.memory_receipts.append(receipt_dict)

        committed_ids = set(
            list(receipt.saved_ids) + list(receipt.updated_ids) + list(receipt.corroborated_ids)
        )
        saved_items: List[str] = []
        if committed_ids:
            try:
                page = svc.inspect(InspectRequest(principal=principal, limit=60))
                for it in page.items:
                    if it.memory_id in committed_ids:
                        saved_items.append(
                            f"{it.subject_name} {it.predicate or 'note'}: {it.display_value}"
                        )
            except Exception:
                pass

        info: Dict[str, Any] = {
            "requested": True,
            "status": receipt.status,
            "saved_count": len(receipt.saved_ids),
            "updated_count": len(receipt.updated_ids),
            "corroborated_count": len(receipt.corroborated_ids),
            "total_committed": len(committed_ids),
            "saved_items": saved_items[:25],
            "rejected_codes": list(receipt.rejected_codes[:8]),
            "clarifications": list(receipt.clarifications[:5]),
        }
        if isinstance(ledger, dict):
            ledger[turn_key] = info

        record_event(
            "MEMORY",
            "task_output_captured",
            status=receipt.status,
            saved_count=len(receipt.saved_ids),
            updated_count=len(receipt.updated_ids),
            corroborated_count=len(receipt.corroborated_ids),
            rejected_codes=receipt.rejected_codes[:5],
        )
        return info
