"""Public MemoryService facade coordinating controls, capture, retrieval, grants, and retention."""

from __future__ import annotations

import os
from pathlib import Path
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

from .controls import (
    apply_no_save,
    edit_memory_item,
    forget_memories,
    inspect_memories,
    manage_learning_rule,
    reveal_contact_value,
)
from .embeddings import EmbedderProtocol
from .extraction import (
    AtlasMemoryLLM,
    MemoryLLMProtocol,
    classify_ingress_control_hint,
    deterministic_parse_controls_and_explicit_saves,
)
from .grants import GrantManager
from .index_worker import EmbeddingIndexWorker
from .longterm.store import SQLiteMemoryStore
from .models import (
    CaptureRequest,
    ChatMessageContext,
    ControlReceipt,
    ControlRequest,
    EphemeralStepContext,
    ExecutionGrantScope,
    ExtractionProposal,
    InspectRequest,
    MemoryContextBundle,
    MemoryError,
    MemoryMetrics,
    MemoryPage,
    MemorySettingsUpdate,
    MemoryUnavailableError,
    MutationReceipt,
    OwnerSettings,
    PrincipalScope,
    ProposedAssertion,
    ProposedEntity,
    ProposedForget,
    ProposedLearningRule,
    Qualifiers,
    ReconcileOutput,
    RetentionContext,
    RetentionMode,
    RetrievalRequest,
    SemanticMode,
    StepMemoryGrant,
    StepMemoryRequest,
    new_id,
    utc_now_iso,
)
from .registry import canonical_predicate
from .resolution import (
    commit_capture_proposal,
    load_resolution_snapshot,
    needs_reconciliation,
)
from .retention import DiagnosticSegmentStore, build_retention_context
from .retrieval import retrieve_memory_bundle
from .session.context import BundleCache
from .procedures import (
    ProcedureCandidate,
    ProcedureRecord,
    forget_procedure,
    save_approved_procedure,
    search_procedures,
)

DEFAULT_MEMORY_ROOT = Path(__file__).resolve().parents[1] / "data" / "memory"


def resolve_local_owner_id(profile_dir: Optional[Path] = None) -> str:
    """Resolve or create a durable local owner UUID bound to the host profile directory."""
    env_owner = os.environ.get("ATLAS_MEMORY_OWNER_ID", "").strip()
    if env_owner:
        return env_owner
    base = profile_dir or DEFAULT_MEMORY_ROOT
    base.mkdir(parents=True, exist_ok=True)
    profile_file = base / "owner_profile.json"
    if profile_file.is_file():
        try:
            import json

            data = json.loads(profile_file.read_text(encoding="utf-8"))
            oid = str(data.get("owner_id") or "").strip()
            if oid:
                return oid
        except Exception:
            pass
    import json

    owner_id = f"owner_{uuid.uuid4().hex[:16]}"
    profile_file.write_text(json.dumps({"owner_id": owner_id}, indent=2), encoding="utf-8")
    return owner_id


class MemoryService:
    """Application service facade implementing the Stage 1 & 2 memory contracts."""

    def __init__(
        self,
        *,
        db_path: Optional[Path | str] = None,
        owner_id: Optional[str] = None,
        workspace_id: str = "default",
        llm: Optional[MemoryLLMProtocol] = None,
        clock: Callable[[], str] = utc_now_iso,
        journal_mode: str = "WAL",
        max_auto_history_per_slot: int = 3,
        semantic_embedder: Optional[EmbedderProtocol] = None,
        semantic_search_enabled: bool = False,
        semantic_default_mode: SemanticMode = "disabled",
    ) -> None:
        self.clock = clock
        self.default_owner_id = owner_id or resolve_local_owner_id()
        self.default_workspace_id = workspace_id
        resolved_db = (
            db_path
            if db_path is not None
            else (DEFAULT_MEMORY_ROOT / self.default_owner_id / "memory.sqlite3")
        )
        self.store = SQLiteMemoryStore(
            resolved_db,
            journal_mode=journal_mode,
            clock=clock,
        )
        self.llm: Optional[MemoryLLMProtocol] = llm
        self.max_auto_history_per_slot = max_auto_history_per_slot
        self.metrics = MemoryMetrics()
        self.bundle_cache = BundleCache()
        self.diagnostic_segments = DiagnosticSegmentStore()
        self.grants = GrantManager(self.store, metrics=self.metrics)
        self._lock = threading.RLock()
        self._on_invalidate_callbacks: List[Callable[[str, str, Optional[str], List[str]], None]] = []
        self.semantic_embedder = semantic_embedder
        self.semantic_search_enabled = bool(semantic_search_enabled and semantic_embedder is not None)
        self.semantic_default_mode: SemanticMode = semantic_default_mode
        self.semantic_worker = (
            EmbeddingIndexWorker(self.store, semantic_embedder) if semantic_embedder is not None else None
        )

    def default_principal(
        self,
        *,
        workspace_id: Optional[str] = None,
        include_personal_scope: Optional[bool] = None,
        is_guest: bool = False,
        temporary_session: bool = False,
        account_context: Optional[str] = None,
    ) -> PrincipalScope:
        ws = workspace_id or self.default_workspace_id
        inc_pers = include_personal_scope
        if inc_pers is None:
            st = self.store.get_scope_state(self.default_owner_id, ws)
            inc_pers = st.settings.include_personal_scope if st else False
        return PrincipalScope(
            owner_id=self.default_owner_id,
            workspace_id=ws,
            include_personal_scope=bool(inc_pers),
            is_guest=is_guest,
            temporary_session=temporary_session,
            account_context=account_context,
        )

    def register_invalidation_hook(
        self, fn: Callable[[str, str, Optional[str], List[str]], None]
    ) -> None:
        with self._lock:
            if fn not in self._on_invalidate_callbacks:
                self._on_invalidate_callbacks.append(fn)

    def _notify_invalidation(
        self,
        owner_id: str,
        workspace_id: str,
        conversation_id: Optional[str],
        memory_ids: List[str],
    ) -> None:
        self.bundle_cache.invalidate_scope(owner_id, workspace_id)
        self.diagnostic_segments.invalidate(
            owner_id=owner_id,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
            memory_ids=memory_ids,
        )
        if conversation_id or memory_ids:
            self.grants.revoke_grants(
                owner_id=owner_id,
                workspace_id=workspace_id,
                memory_ids=memory_ids if memory_ids else None,
            )
        with self._lock:
            callbacks = list(self._on_invalidate_callbacks)
        for fn in callbacks:
            try:
                fn(owner_id, workspace_id, conversation_id, memory_ids)
            except Exception:
                pass

    def get_settings(self, principal: PrincipalScope) -> OwnerSettings:
        state = self.store.ensure_scope(principal.owner_id, principal.workspace_id)
        return state.settings

    def update_settings(
        self, principal: PrincipalScope, update: MemorySettingsUpdate
    ) -> OwnerSettings:
        if principal.is_guest:
            raise MemoryError("Guests cannot change owner memory settings.")
        settings = self.store.update_settings(principal.owner_id, principal.workspace_id, update)
        self.bundle_cache.invalidate_scope(principal.owner_id, principal.workspace_id)
        if update.memory_enabled is False or update.retrieval_enabled is False:
            self.grants.revoke_grants(owner_id=principal.owner_id, workspace_id=principal.workspace_id)
        return settings

    def resolve_ingress_retention(
        self,
        principal: PrincipalScope,
        *,
        conversation_id: str,
        user_message: str,
        diagnostic_mode: str = "minimized",
        one_turn_no_save: bool = False,
    ) -> RetentionContext:
        """Determine safe RetentionContext BEFORE tracing or calling any model."""
        hint = classify_ingress_control_hint(user_message)
        temp_mode = principal.temporary_session or hint["temporary_session"]
        no_save = one_turn_no_save or hint["no_save"] or hint["one_turn_no_save"]
        if not no_save and not temp_mode:
            try:
                with self.store.read_connection() as con:
                    row = con.execute(
                        """
                        SELECT no_save FROM conversation_controls
                        WHERE owner_id = ? AND workspace_id = ? AND conversation_id = ?;
                        """,
                        (principal.owner_id, principal.workspace_id, conversation_id),
                    ).fetchone()
                    if row and row["no_save"] == 1:
                        no_save = True
            except MemoryUnavailableError:
                pass

        mode: RetentionMode = (
            "temporary" if temp_mode else ("no_save" if no_save else "normal")
        )
        eff_diag = "off" if mode in {"no_save", "temporary"} else diagnostic_mode
        return build_retention_context(
            retention_mode=mode,
            diagnostic_mode=eff_diag,  # type: ignore[arg-type]
            owner_id=principal.owner_id,
            workspace_id=principal.workspace_id,
            conversation_id=conversation_id,
            temporary_session=temp_mode,
        )

    def process_controls(self, request: ControlRequest) -> ControlReceipt:
        """Execute a typed control transaction (inspect, edit, forget, no_save, rules, settings)."""
        kind = request.control_kind
        if kind == "inspect":
            page = self.inspect(InspectRequest(principal=request.principal, limit=50))
            if not page.items and not page.learning_rules:
                reply = "No saved memories in this workspace."
            else:
                lines = [
                    f"- [{it.context_kind}] {it.subject_name} {it.predicate or 'note'}: {it.display_value} (rev {it.revision})"
                    for it in page.items
                ]
                reply = "Saved memories:\n" + "\n".join(lines)
            return ControlReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                control_kind="inspect",
                status="committed",
                reply_text=reply,
                mutation_generation=page.mutation_generation,
                deletion_generation=page.deletion_generation,
            )

        if kind == "edit":
            receipt = edit_memory_item(self.store, request)
            if receipt.status == "committed":
                self._notify_invalidation(
                    request.principal.owner_id,
                    request.principal.workspace_id,
                    None,
                    receipt.affected_ids,
                )
            return receipt

        if kind == "forget":
            receipt = forget_memories(self.store, request)
            if receipt.status == "committed":
                self._notify_invalidation(
                    request.principal.owner_id,
                    request.principal.workspace_id,
                    None,
                    receipt.affected_ids,
                )
            return receipt

        if kind in {"no_save", "one_turn_no_save"}:
            receipt = apply_no_save(
                self.store, request, one_turn_only=(kind == "one_turn_no_save")
            )
            if receipt.status == "committed":
                self._notify_invalidation(
                    request.principal.owner_id,
                    request.principal.workspace_id,
                    request.conversation_id if kind == "no_save" else None,
                    receipt.affected_ids,
                )
            return receipt

        if kind == "temporary_session":
            self.bundle_cache.invalidate_scope(
                request.principal.owner_id, request.principal.workspace_id
            )
            return ControlReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                control_kind="temporary_session",
                status="committed",
                reply_text="Temporary session active: personal memory read/write and content retention are disabled.",
                temporary_session=True,
                no_save_active=True,
                invalidate_bundle_cache=True,
            )

        if kind in {"add_learning_rule", "remove_learning_rule"}:
            receipt = manage_learning_rule(self.store, request)
            if receipt.status == "committed":
                self._notify_invalidation(
                    request.principal.owner_id,
                    request.principal.workspace_id,
                    None,
                    [],
                )
            return receipt

        if kind == "update_settings" and request.settings_update is not None:
            updated = self.update_settings(request.principal, request.settings_update)
            return ControlReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                control_kind="update_settings",
                status="committed",
                reply_text=(
                    f"Memory settings updated (enabled={updated.memory_enabled}, "
                    f"capture={updated.capture_enabled}, retrieval={updated.retrieval_enabled})."
                ),
                invalidate_bundle_cache=True,
            )

        return ControlReceipt(
            receipt_id=new_id("rcpt"),
            operation_id=request.operation_id,
            control_kind=kind,
            status="noop",
            reply_text="No memory control action taken.",
        )

    def capture(self, request: CaptureRequest) -> MutationReceipt:
        """Interpret/validate proposals from current user text and commit atomically."""
        principal = request.principal
        owner_id = principal.owner_id
        workspace_id = principal.workspace_id

        try:
            scope_state = self.store.ensure_scope(owner_id, workspace_id)
        except MemoryUnavailableError:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="unavailable",
                rejected_codes=["memory_db_unavailable"],
            )

        if principal.is_guest or principal.temporary_session or request.retention_mode in {"no_save", "temporary"}:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["guest_or_no_save_active"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
            )

        prior = self.store.find_receipt_by_operation(owner_id, workspace_id, request.operation_id)
        if prior is not None:
            counts = prior.get("counts") or {}
            return MutationReceipt(
                receipt_id=prior["receipt_id"],
                operation_id=prior["operation_id"],
                source_event_id=prior["source_event_id"],
                status=prior["status"],
                saved_ids=[],
                updated_ids=[],
                corroborated_ids=[],
                deleted_ids=[],
                rejected_codes=list(prior.get("reason_codes") or []),
                mutation_generation=int(prior["mutation_generation"]),
                deletion_generation=int(prior["deletion_generation"]),
                replayed_receipt=True,
            )

        replay = self.store.check_replay_and_controls(
            owner_id,
            workspace_id,
            source_event_id=request.source_event_id,
            conversation_id=request.conversation_id,
            message_pos=request.message_pos,
            source_time=request.source_time,
            is_backfill=request.is_backfill,
        )
        if replay["already_processed"]:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="noop",
                rejected_codes=["already_ingested"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
                replayed_receipt=True,
            )
        if replay["no_save_active"]:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["no_save_active"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
            )
        if replay["blocked_by_cutoff"] or replay["blocked_by_barrier"]:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["blocked_by_deletion_barrier"],
                mutation_generation=scope_state.mutation_generation,
                deletion_generation=scope_state.deletion_generation,
            )

        now_iso = self.clock()
        self.store.purge_or_transition_expired(owner_id, workspace_id, now_iso)
        snap = load_resolution_snapshot(self.store, owner_id, workspace_id)

        proposal = request.precomputed_proposal
        if proposal is None:
            if not scope_state.settings.memory_enabled:
                return MutationReceipt(
                    receipt_id=new_id("rcpt"),
                    operation_id=request.operation_id,
                    source_event_id=request.source_event_id,
                    status="skipped",
                    rejected_codes=["memory_disabled"],
                    mutation_generation=snap.scope_state.mutation_generation,
                    deletion_generation=snap.scope_state.deletion_generation,
                )
            if self.llm is None:
                return MutationReceipt(
                    receipt_id=new_id("rcpt"),
                    operation_id=request.operation_id,
                    source_event_id=request.source_event_id,
                    status="noop",
                    mutation_generation=snap.scope_state.mutation_generation,
                    deletion_generation=snap.scope_state.deletion_generation,
                )
            try:
                proposal, tokens = self.llm.extract_proposals(
                    request.source_text,
                    request.recent_turns,
                    snap.rules,
                    list(snap.entity_names.values()),
                    request.source_time,
                )
                self.metrics.model_calls += 1
                self.metrics.tokens_used += tokens
            except Exception:
                return MutationReceipt(
                    receipt_id=new_id("rcpt"),
                    operation_id=request.operation_id,
                    source_event_id=request.source_event_id,
                    status="unavailable",
                    rejected_codes=["extraction_model_unavailable"],
                    mutation_generation=snap.scope_state.mutation_generation,
                    deletion_generation=snap.scope_state.deletion_generation,
                )

        if proposal.is_guest_session:
            return MutationReceipt(
                receipt_id=new_id("rcpt"),
                operation_id=request.operation_id,
                source_event_id=request.source_event_id,
                status="skipped",
                rejected_codes=["guest_session"],
                mutation_generation=snap.scope_state.mutation_generation,
                deletion_generation=snap.scope_state.deletion_generation,
            )

        reconcile_out = ReconcileOutput()
        if self.llm is not None and needs_reconciliation(proposal, snap):
            try:
                reconcile_out, r_tokens = self.llm.reconcile(request.source_text, proposal, snap)
                self.metrics.model_calls += 1
                self.metrics.tokens_used += r_tokens
            except Exception:
                reconcile_out = ReconcileOutput()

        receipt = commit_capture_proposal(
            self.store,
            request,
            proposal,
            reconcile_out,
            snap,
            now_iso=now_iso,
            max_auto_history_per_slot=self.max_auto_history_per_slot,
        )
        self.metrics.candidates_admitted += len(receipt.saved_ids) + len(receipt.updated_ids)
        for code in receipt.rejected_codes:
            self.metrics.candidates_rejected_by_code[code] = (
                self.metrics.candidates_rejected_by_code.get(code, 0) + 1
            )
        if receipt.saved_ids or receipt.updated_ids or receipt.deleted_ids:
            self.bundle_cache.invalidate_scope(owner_id, workspace_id)
        return receipt

    def retrieve(self, request: RetrievalRequest) -> MemoryContextBundle:
        try:
            bundle = retrieve_memory_bundle(
                self.store,
                request,
                cache=None if request.include_procedures else self.bundle_cache,
                metrics=self.metrics,
                semantic_embedder=self.semantic_embedder,
                semantic_search_enabled=self.semantic_search_enabled,
            )
            if request.include_procedures and request.procedure_query:
                records = self.search_procedures(request.principal, request.procedure_query)
                bundle.procedures = [
                    {
                        "procedure_id": item.procedure_id,
                        "revision": item.revision,
                        "procedure_kind": item.procedure_kind,
                        "site_origin": item.site_origin,
                        "title": item.title,
                        "trigger_text": item.trigger_text,
                        "steps": list(item.steps),
                        "constraints": list(item.constraints),
                        "status": item.status,
                    }
                    for item in records
                ]
            return bundle
        except MemoryUnavailableError:
            return MemoryContextBundle(
                owner_id=request.principal.owner_id,
                workspace_id=request.principal.workspace_id,
                generation=0,
                deletion_generation=0,
                retrieval_mode="disabled",
                unavailable=True,
                missing_information=["memory_db_unavailable"],
            )

    def configure_semantic_index(
        self,
        embedder: EmbedderProtocol,
        *,
        activate: bool = False,
        enable_search: bool = False,
        semantic_mode: SemanticMode = "shadow",
        workspace_id: Optional[str] = None,
    ) -> None:
        self.semantic_embedder = embedder
        self.semantic_worker = EmbeddingIndexWorker(self.store, embedder)
        self.semantic_worker.ensure_profile()
        self.semantic_search_enabled = bool(enable_search)
        self.semantic_default_mode = semantic_mode if enable_search else "disabled"
        if activate:
            ws = workspace_id or self.default_workspace_id
            self.store.set_active_embedding_profile(
                self.default_owner_id, ws, embedder.profile_id
            )

    def run_semantic_index_batch(self, *, limit: int = 8) -> Dict[str, int]:
        if self.semantic_worker is None:
            return {"claimed": 0, "processed": 0, "attached": 0, "failed": 0}
        return self.semantic_worker.process_batch(limit=limit)

    def save_procedure(
        self,
        principal: PrincipalScope,
        candidate: ProcedureCandidate,
        *,
        conversation_id: str = "",
        retention_mode: RetentionMode = "normal",
    ) -> Optional[ProcedureRecord]:
        if retention_mode in {"no_save", "temporary"} or principal.temporary_session:
            return None
        return save_approved_procedure(
            self.store, principal, candidate, conversation_id=conversation_id
        )

    def search_procedures(
        self,
        principal: PrincipalScope,
        query: str,
        *,
        site_origin: Optional[str] = None,
        limit: int = 10,
    ) -> List[ProcedureRecord]:
        return search_procedures(
            self.store, principal, query, site_origin=site_origin, limit=limit
        )

    def forget_procedure(self, principal: PrincipalScope, procedure_id: str) -> bool:
        return forget_procedure(self.store, principal, procedure_id)

    def forget(self, request: ControlRequest) -> ControlReceipt:
        return forget_memories(self.store, request)

    def apply_no_save(self, request: ControlRequest, *, one_turn_only: bool = False) -> ControlReceipt:
        return apply_no_save(self.store, request, one_turn_only=one_turn_only)

    def inspect(self, request: InspectRequest) -> MemoryPage:
        return inspect_memories(self.store, request)

    def reveal_contact(self, principal: PrincipalScope, memory_id: str) -> str:
        return reveal_contact_value(self.store, principal, memory_id)

    def issue_grant(self, request: StepMemoryRequest) -> StepMemoryGrant:
        return self.grants.issue_grant(request)

    def resolve_grant(
        self, grant_id: str, execution_scope: ExecutionGrantScope
    ) -> EphemeralStepContext:
        return self.grants.resolve_grant(grant_id, execution_scope)

    def revoke_grants(self, **kwargs: Any) -> int:
        return self.grants.revoke_grants(**kwargs)

    def interpret_turn_controls(
        self,
        principal: PrincipalScope,
        *,
        conversation_id: str,
        message_pos: int,
        user_message: str,
        recent_turns: Optional[List[ChatMessageContext]] = None,
        source_time: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> Tuple[Optional[ControlReceipt], Optional[ExtractionProposal]]:
        """Interpret current turn for controls or mixed requests before task DAG execution."""
        ts = source_time or self.clock()
        det = deterministic_parse_controls_and_explicit_saves(user_message)
        proposal = det
        looks_read_only = bool(
            re.search(
                r"^\s*(?:what|who|where|when|which|why|how|do\s+i|can\s+i|could\s+i|tell\s+me|show\s+me|find|check|look\s+up)\b",
                user_message or "",
                re.IGNORECASE,
            )
            or (user_message or "").strip().endswith("?")
        )
        has_memory_write_cue = bool(
            re.search(r"\b(?:remember|save|store|keep\s+in\s+memory|note\s+that|correct|update)\b", user_message or "", re.IGNORECASE)
        )
        has_action_cue = bool(
            re.search(r"\b(?:send|open|browse|search|create|schedule|buy|pay|submit|run|download|upload)\b", user_message or "", re.IGNORECASE)
        )
        if proposal is None and self.llm is not None and (has_memory_write_cue or not looks_read_only) and not has_action_cue:
            try:
                snap = load_resolution_snapshot(self.store, principal.owner_id, principal.workspace_id)
                proposal, tokens = self.llm.extract_proposals(
                    user_message,
                    recent_turns or [],
                    snap.rules,
                    list(snap.entity_names.values()),
                    ts,
                )
                self.metrics.model_calls += 1
                self.metrics.tokens_used += tokens
            except Exception:
                proposal = ExtractionProposal(has_task_component=True)

        if proposal is None:
            return None, None

        if proposal.conflicting_no_save_and_remember:
            return (
                ControlReceipt(
                    receipt_id=new_id("rcpt"),
                    operation_id=operation_id or new_id("op"),
                    control_kind="no_save",
                    status="clarification_required",
                    reply_text=(
                        "You asked not to save this conversation while also asking to remember something. "
                        "Should I keep the conversation no-save or save that specific item?"
                    ),
                    clarifications=["Resolve contradiction between no-save and remember request."],
                    no_save_active=True,
                ),
                proposal,
            )

        if proposal.temporary_session:
            rcpt = self.process_controls(
                ControlRequest(
                    principal=principal,
                    operation_id=operation_id or new_id("op"),
                    conversation_id=conversation_id,
                    message_pos=message_pos,
                    source_time=ts,
                    control_kind="temporary_session",
                    user_text=user_message,
                )
            )
            return rcpt, proposal

        if proposal.no_save_this_conversation or proposal.one_turn_no_save:
            rcpt = self.process_controls(
                ControlRequest(
                    principal=principal,
                    operation_id=operation_id or new_id("op"),
                    conversation_id=conversation_id,
                    message_pos=message_pos,
                    source_time=ts,
                    control_kind="one_turn_no_save" if proposal.one_turn_no_save else "no_save",
                    user_text=user_message,
                )
            )
            return rcpt, proposal

        if proposal.forget_requests:
            fr = proposal.forget_requests[0]
            rcpt = self.process_controls(
                ControlRequest(
                    principal=principal,
                    operation_id=operation_id or new_id("op"),
                    conversation_id=conversation_id,
                    message_pos=message_pos,
                    source_time=ts,
                    control_kind="forget",
                    user_text=user_message,
                    forget_selector=fr,
                )
            )
            return rcpt, proposal

        if proposal.learning_rule_requests:
            lr = proposal.learning_rule_requests[0]
            rcpt = self.process_controls(
                ControlRequest(
                    principal=principal,
                    operation_id=request_op_id(operation_id),
                    conversation_id=conversation_id,
                    message_pos=message_pos,
                    source_time=ts,
                    control_kind="remove_learning_rule" if lr.action == "remove" else "add_learning_rule",
                    user_text=user_message,
                    learning_rule=lr,
                )
            )
            return rcpt, proposal

        if proposal.control_kind == "inspect":
            from .extraction import _TASK_CUE_RE

            if proposal.has_task_component and not _TASK_CUE_RE.search(user_message or ""):
                proposal = proposal.model_copy(update={"has_task_component": False})
            rcpt = self.process_controls(
                ControlRequest(
                    principal=principal,
                    operation_id=request_op_id(operation_id),
                    conversation_id=conversation_id,
                    message_pos=message_pos,
                    source_time=ts,
                    control_kind="inspect",
                    user_text=user_message,
                )
            )
            if (proposal.target_predicates or proposal.target_entity_names) and rcpt.status == "committed":
                page = self.inspect(InspectRequest(principal=principal, limit=50))
                want_preds = {canonical_predicate(p) or p for p in proposal.target_predicates}
                want_names = {n.strip().lower() for n in proposal.target_entity_names if n.strip()}
                matched = [
                    it
                    for it in page.items
                    if (not want_preds or (it.predicate or "") in want_preds)
                    and (not want_names or it.subject_name.strip().lower() in want_names)
                ]
                if matched:
                    lines = [f"- {it.subject_name} {it.predicate or 'note'}: {it.display_value}" for it in matched]
                    rcpt = rcpt.model_copy(update={"reply_text": "From your saved personal memory:\n" + "\n".join(lines)})
                elif want_preds or want_names:
                    rcpt = rcpt.model_copy(
                        update={"reply_text": "No matching fact is currently saved in your personal memory."}
                    )
            return rcpt, proposal

        return None, proposal

    # --- Explicit Stage-1 Vertical Slice Helpers ---

    def save_explicit_relationship(
        self,
        principal: PrincipalScope,
        *,
        person_name: str,
        predicate: str = "relationship.reports_to",
        organization_name: Optional[str] = None,
        conversation_id: str = "ui_explicit",
        message_pos: int = -1,
        source_text: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> MutationReceipt:
        text = source_text or f"{person_name} ({predicate})"
        prop = ExtractionProposal(
            proposed_entities=[
                ProposedEntity(temp_ref="p1", entity_type="person", display_name=person_name)
            ],
            proposed_assertions=[
                ProposedAssertion(
                    subject_ref="self",
                    predicate=predicate,
                    object_ref="p1",
                    qualifiers=Qualifiers(organization_name=organization_name),
                    capture_mode="explicit",
                    retention_intent="keep",
                    evidence_kind="self_report",
                )
            ],
        )
        return self.capture(
            CaptureRequest(
                principal=principal,
                operation_id=operation_id or new_id("cap"),
                conversation_id=conversation_id,
                message_pos=message_pos,
                source_text=text,
                source_time=self.clock(),
                precomputed_proposal=prop,
            )
        )

    def save_explicit_contact(
        self,
        principal: PrincipalScope,
        *,
        person_name: str,
        predicate: str,
        value: str,
        contact_label: str = "work",
        organization_name: Optional[str] = None,
        conversation_id: str = "ui_explicit",
        message_pos: int = -1,
        source_text: Optional[str] = None,
        operation_id: Optional[str] = None,
    ) -> MutationReceipt:
        text = source_text or f"Save {person_name}'s {contact_label} {predicate}: {value}"
        prop = ExtractionProposal(
            proposed_entities=[
                ProposedEntity(temp_ref="p1", entity_type="person", display_name=person_name)
            ],
            proposed_assertions=[
                ProposedAssertion(
                    subject_ref="p1",
                    predicate=predicate,
                    value_text=value,
                    qualifiers=Qualifiers(
                        contact_label=contact_label,
                        organization_name=organization_name,
                    ),
                    capture_mode="explicit",
                    retention_intent="keep",
                    evidence_kind="reported_by_user",
                )
            ],
        )
        return self.capture(
            CaptureRequest(
                principal=principal,
                operation_id=operation_id or new_id("cap"),
                conversation_id=conversation_id,
                message_pos=message_pos,
                source_text=text,
                source_time=self.clock(),
                precomputed_proposal=prop,
            )
        )


def request_op_id(operation_id: Optional[str]) -> str:
    return operation_id or new_id("op")
