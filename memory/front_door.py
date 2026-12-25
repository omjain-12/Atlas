"""FrontDoor application service: deterministic policy + bounded LLM fallback + generation safety."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from capabilities.runtime_flags import flag_enabled, int_flag

from .extraction import deterministic_parse_controls_and_explicit_saves
from .front_door_llm import FrontDoorLLMProtocol
from .front_door_policy import (
    FrontDoorAnswerValidationError,
    RouteHints,
    can_answer_deterministically,
    classify_route_hints,
    enforce_front_door_policy,
    select_deterministic_facts,
    validate_answer_support,
)
from .models import (
    ControlReceipt,
    FrontDoorCapability,
    FrontDoorPolicyContext,
    FrontDoorReasonCode,
    MainAgentHandoff,
    MemoryAnswer,
    MemoryContextBundle,
    FrontDoorDecision,
    FrontDoorDisposition,
    FrontDoorModelOutput,
    FrontDoorRequest,
    FrontDoorResult,
    MemoryQueryPlan,
    MemoryTurnRequest,
    PrincipalScope,
    RetrievalRequest,
    RetrievedFact,
)
from .query_planning import build_memory_query_plan, infer_memory_intent


def front_door_enabled() -> bool:
    return flag_enabled("ATLAS_FRONT_DOOR_ENABLED", False)


def front_door_shadow_enabled() -> bool:
    return flag_enabled("ATLAS_FRONT_DOOR_SHADOW", False)


def front_door_allow_drafts() -> bool:
    return flag_enabled("ATLAS_FRONT_DOOR_ALLOW_DRAFTS", False)


def front_door_deterministic_fastpath() -> bool:
    return flag_enabled("ATLAS_MEMORY_DETERMINISTIC_FASTPATH", True)


def front_door_max_tokens() -> int:
    return int_flag("ATLAS_FRONT_DOOR_MAX_TOKENS", 512, minimum=64)


def front_door_timeout_ms() -> int:
    return int_flag("ATLAS_FRONT_DOOR_TIMEOUT_MS", 1500, minimum=50)


class FrontDoorMemoryTools:
    """Bounded, read-scoped adapters exposed to the front-door model only."""

    def __init__(self, memory_service: Any, principal: PrincipalScope, *, max_calls: int = 2) -> None:
        self.memory_service = memory_service
        self.principal = principal
        self.max_calls = max(0, int(max_calls))
        self.calls = 0

    def _check_budget(self) -> None:
        if self.calls >= self.max_calls:
            raise RuntimeError("Front-door memory-tool budget exhausted.")
        self.calls += 1

    def search(self, request: RetrievalRequest) -> MemoryContextBundle:
        self._check_budget()
        if request.principal != self.principal:
            raise PermissionError("Memory search principal does not match the authorized scope.")
        return self.memory_service.retrieve(request)

    def resolve_relationship(self, request: RetrievalRequest) -> MemoryContextBundle:
        self._check_budget()
        if request.principal != self.principal:
            raise PermissionError("Relationship lookup principal does not match the authorized scope.")
        return self.memory_service.retrieve(request)

    def inspect(self, request: Any) -> Any:
        self._check_budget()
        if request.principal != self.principal:
            raise PermissionError("Memory inspect principal does not match the authorized scope.")
        return self.memory_service.inspect(request)

    def propose_save(self, source_text: str, *, conversation_id: str = "", message_pos: int = 0) -> Any:
        proposal = deterministic_parse_controls_and_explicit_saves(source_text)
        return proposal

    def propose_update(self, source_text: str, *, conversation_id: str = "", message_pos: int = 0) -> Any:
        proposal = deterministic_parse_controls_and_explicit_saves(source_text)
        return proposal

    def propose_forget(self, source_text: str, *, conversation_id: str = "", message_pos: int = 0) -> Any:
        proposal = deterministic_parse_controls_and_explicit_saves(source_text)
        return proposal


class FrontDoor:
    """In-process memory-first front_door in front of MainAgent planning and worker dispatch."""

    def __init__(
        self,
        memory_service: Any,
        *,
        front_door_llm: Optional[FrontDoorLLMProtocol] = None,
        default_shadow_mode: Optional[bool] = None,
        default_allow_drafts: Optional[bool] = None,
        default_deterministic_fastpath: Optional[bool] = None,
    ) -> None:
        self.memory_service = memory_service
        self.front_door_llm: Optional[FrontDoorLLMProtocol] = front_door_llm
        self.default_shadow_mode = default_shadow_mode
        self.default_allow_drafts = default_allow_drafts
        self.default_deterministic_fastpath = default_deterministic_fastpath

    def _effective_principal(
        self, principal: PrincipalScope, retention_mode: str
    ) -> PrincipalScope:
        if retention_mode == "temporary" and not getattr(principal, "temporary_session", False):
            return principal.model_copy(update={"temporary_session": True})
        return principal

    def _live_scope_generations(
        self, principal: PrincipalScope, bundle: MemoryContextBundle
    ) -> Dict[str, Tuple[int, int, int]]:
        store = getattr(self.memory_service, "store", None)
        if store is None:
            return {}
        out: Dict[str, Tuple[int, int, int]] = {}
        try:
            ws_keys = list(bundle.scope_generations.keys()) or [bundle.workspace_id]
            for ws in ws_keys:
                st = store.get_scope_state(principal.owner_id, ws)
                if st is not None:
                    out[ws] = (
                        int(st.mutation_generation),
                        int(st.deletion_generation),
                        int(st.search_generation),
                    )
        except Exception:
            return {}
        return out

    def _bundle_generations_current(
        self, bundle: MemoryContextBundle, principal: PrincipalScope
    ) -> bool:
        """Verify memory mutation & deletion generations have not drifted since retrieval."""
        if bundle.unavailable or principal.is_guest or principal.temporary_session:
            return True
        store = getattr(self.memory_service, "store", None)
        if store is None:
            return True
        live = self._live_scope_generations(principal, bundle)
        if not live:
            return True
        if bundle.scope_generations:
            for ws, expected in bundle.scope_generations.items():
                cur = live.get(ws)
                if cur is None:
                    return False
                if int(cur[0]) != int(expected[0]) or int(cur[1]) != int(expected[1]):
                    return False
            return True
        cur_primary = live.get(bundle.workspace_id)
        if cur_primary is None:
            return False
        return (
            int(cur_primary[0]) == int(bundle.generation)
            and int(cur_primary[1]) == int(bundle.deletion_generation)
        )

    def _retrieve_bundle(
        self, plan: MemoryQueryPlan, request: FrontDoorRequest
    ) -> MemoryContextBundle:
        semantic_mode = request.semantic_mode
        if semantic_mode is None:
            semantic_mode = getattr(self.memory_service, "semantic_default_mode", "disabled")
        ret_req = RetrievalRequest(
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
            semantic_mode=semantic_mode,
            required_slots=list(plan.required_slots),
            allowed_context_kinds=list(plan.allowed_context_kinds),
            contact_access_intent=plan.contact_access_intent,
            include_history=plan.history_requested,
            temporal_filter=plan.temporal_filter,
            token_budget=plan.token_budget,
            mode_hint=plan.mode_hint,
            query_plan=plan,
        )
        return self.memory_service.retrieve(ret_req)

    def answer_from_bundle(
        self,
        user_text: str,
        bundle: MemoryContextBundle,
        request: FrontDoorRequest,
    ) -> MemoryAnswer:
        """Deterministically format an exact/graph/contact memory answer strictly from bundle records."""
        if bundle.unavailable:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.MEMORY_DB_UNAVAILABLE.value,
                "Memory bundle is unavailable.",
            )
        if bundle.conflicts or bundle.traversal_incomplete or bundle.missing_slots:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value,
                "Bundle contains unresolved conflicts or missing required slots.",
            )

        intent = infer_memory_intent(user_text)
        # 1. Contact lookup deterministic renderer (masked unless host policy allows contact reveal).
        if bundle.permitted_contact_refs and (
            (bundle.query_plan and bundle.query_plan.effective_mode == "contact")
            or intent.contact_access_intent == "lookup"
        ):
            distinct_subjects = {c.subject_entity_id for c in bundle.permitted_contact_refs}
            if len(distinct_subjects) > 1:
                raise FrontDoorAnswerValidationError(
                    FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value,
                    "Multiple matching contacts found; clarify target person.",
                )
            want_email = "contact.email" in (intent.target_predicates or [])
            want_phone = "contact.phone" in (intent.target_predicates or [])
            selected_refs = [
                c
                for c in bundle.permitted_contact_refs
                if (not want_email and not want_phone)
                or (want_email and c.predicate == "contact.email")
                or (want_phone and c.predicate == "contact.phone")
            ] or list(bundle.permitted_contact_refs)

            lines: List[str] = []
            refs: List[Tuple[str, int]] = []
            limitations: List[str] = []
            for rp in bundle.relation_paths:
                for ref in rp.memory_refs:
                    pair = (ref[0], int(ref[1]))
                    if pair not in refs:
                        refs.append(pair)

            for cref in selected_refs:
                label = "email" if cref.predicate == "contact.email" else "phone"
                refs.append((cref.memory_id, cref.revision))
                if (
                    request.allow_contact_reveal
                    and not request.principal.is_guest
                    and not request.principal.temporary_session
                    and request.retention_mode != "temporary"
                ):
                    try:
                        raw_val = self.memory_service.reveal_contact(
                            request.principal, cref.memory_id
                        )
                        lines.append(f"{cref.subject_name}'s {label} is {raw_val}.")
                    except Exception as exc:
                        raise FrontDoorAnswerValidationError(
                            FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value,
                            f"Failed authorized contact reveal: {exc}",
                        ) from exc
                else:
                    lines.append(
                        f"{cref.subject_name}'s {label} is {cref.masked_value} "
                        "(masked; full disclosure requires host contact reveal permission)."
                    )
                    limitations.append("Contact value masked by host disclosure policy.")

            return MemoryAnswer(
                text=" ".join(lines),
                memory_refs=refs,
                unsupported_claims=[],
                limitations=limitations,
            )

        # 2. Gather matching typed facts / preferences / relation paths without fabricating prose.
        history_ok = bool(bundle.query_plan and bundle.query_plan.history_requested)
        selected_facts = select_deterministic_facts(user_text, bundle)

        if not selected_facts and bundle.relation_paths:
            rp = bundle.relation_paths[0]
            if rp.lifecycle != "historical" or history_ok:
                refs = [(r[0], int(r[1])) for r in rp.memory_refs]
                if refs:
                    text = rp.path_text.strip()
                    if rp.valid_from or rp.valid_to:
                        span = f" ({rp.valid_from or '?'} to {rp.valid_to or 'present'})"
                        if span.strip() not in text:
                            text = f"{text}{span}"
                    return MemoryAnswer(
                        text=text, memory_refs=refs, unsupported_claims=[], limitations=[]
                    )

        if not selected_facts:
            raise FrontDoorAnswerValidationError(
                FrontDoorReasonCode.NO_MATCHING_MEMORY.value,
                "No deterministic matching fact present in bundle.",
            )

        snippets: List[str] = []
        refs_out: List[Tuple[str, int]] = []
        for f in selected_facts:
            claim = f.rendered_claim.strip()
            if f.lifecycle == "historical" and not claim.lower().startswith("historical"):
                claim = f"Historical record: {claim}"
            if (f.valid_from or f.valid_to) and str(f.valid_from or "") not in claim:
                claim = f"{claim} ({f.valid_from or '?'} to {f.valid_to or 'present'})"
            snippets.append(claim)
            refs_out.append((f.memory_id, f.revision))

        return MemoryAnswer(
            text=" ".join(snippets),
            memory_refs=refs_out,
            unsupported_claims=[],
            limitations=[],
        )

    def build_main_handoff(
        self,
        request: FrontDoorRequest,
        bundle: Optional[MemoryContextBundle],
        decision: FrontDoorDecision,
    ) -> MainAgentHandoff:
        """Build a one-way MainAgentHandoff preserving exact original objective and generations."""
        objective = request.user_text.strip() or request.user_text
        return MainAgentHandoff(
            original_objective=objective,
            query_plan=bundle.query_plan if bundle is not None else None,
            bundle_id=bundle.bundle_id if bundle is not None else decision.bundle_id,
            bundle_generation=bundle.generation if bundle is not None else decision.bundle_generation,
            bundle_deletion_generation=bundle.deletion_generation if bundle is not None else None,
            handoff_reason=decision.handoff_reason,
            required_capabilities=list(decision.required_capabilities),
            reason_codes=list(decision.policy_reason_codes),
            missing_slots=list(decision.missing_slots),
            conflict_refs=list(decision.conflict_refs),
            retention_mode=request.retention_mode,
        )

    def _finalize_result(
        self,
        *,
        t0: float,
        decision: FrontDoorDecision,
        request: FrontDoorRequest,
        bundle: Optional[MemoryContextBundle],
        query_plan: Optional[MemoryQueryPlan],
        answer: Optional[MemoryAnswer] = None,
        tokens_used: int = 0,
        shadow_mode: bool = False,
        shadow_decision: Optional[FrontDoorDecision] = None,
    ) -> FrontDoorResult:
        latency_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
        metrics = getattr(self.memory_service, "metrics", None)
        eff_decision = decision
        eff_shadow = shadow_decision

        if shadow_mode:
            eff_shadow = decision
            shadow_codes = list(
                dict.fromkeys([FrontDoorReasonCode.SHADOW_MODE.value, *decision.policy_reason_codes])
            )
            eff_decision = FrontDoorDecision(
                disposition=FrontDoorDisposition.HANDOFF,
                handoff_reason=decision.handoff_reason or "FrontDoor shadow mode: continuing to MainAgent.",
                required_capabilities=list(decision.required_capabilities) or ["main"],
                missing_slots=list(decision.missing_slots),
                conflict_refs=list(decision.conflict_refs),
                policy_reason_codes=shadow_codes,
                bundle_id=bundle.bundle_id if bundle is not None else decision.bundle_id,
                bundle_generation=bundle.generation if bundle is not None else decision.bundle_generation,
                model_used=decision.model_used,
                model_name=decision.model_name,
            )

        handoff: Optional[MainAgentHandoff] = None
        if eff_decision.disposition == FrontDoorDisposition.HANDOFF:
            handoff = self.build_main_handoff(request, bundle, eff_decision)

        if metrics is not None:
            metrics.front_door_calls_total += 1
            metrics.front_door_latency_ms += latency_ms
            metrics.front_door_tokens_used += int(tokens_used)
            metrics.tokens_used += int(tokens_used)
            disp_key = (eff_shadow or eff_decision).disposition.value
            metrics.front_door_route_counts[disp_key] = (
                metrics.front_door_route_counts.get(disp_key, 0) + 1
            )
            if eff_decision.disposition == FrontDoorDisposition.HANDOFF:
                metrics.front_door_handoff_total += 1
            if eff_decision.disposition == FrontDoorDisposition.RESPOND:
                metrics.main_planner_calls_avoided += 1

        return FrontDoorResult(
            decision=eff_decision,
            bundle=bundle,
            query_plan=query_plan,
            answer=answer if eff_decision.disposition == FrontDoorDisposition.RESPOND else None,
            handoff=handoff,
            latency_ms=latency_ms,
            tokens_used=tokens_used,
            shadow_decision=eff_shadow,
        )

    def _try_deterministic_answer(
        self,
        bundle: MemoryContextBundle,
        plan: MemoryQueryPlan,
        request: FrontDoorRequest,
        intent_hints: Any,
        route_hints: RouteHints,
        *,
        t0: float,
        shadow_mode: bool,
    ) -> Optional[FrontDoorResult]:
        if not can_answer_deterministically(
            bundle, request, intent_hints=intent_hints, route_hints=route_hints
        ):
            return None

        cur_bundle = bundle
        if not self._bundle_generations_current(cur_bundle, plan.principal):
            metrics = getattr(self.memory_service, "metrics", None)
            if metrics is not None:
                metrics.front_door_bundle_generation_mismatch_total += 1
            cur_bundle = self._retrieve_bundle(plan, request)
            if not self._bundle_generations_current(cur_bundle, plan.principal) or not can_answer_deterministically(
                cur_bundle, request, intent_hints=intent_hints, route_hints=route_hints
            ):
                dec = FrontDoorDecision(
                    disposition=FrontDoorDisposition.CLARIFY,
                    clarification_question=(
                        "Your personal memory changed during lookup; please repeat or clarify your request."
                    ),
                    policy_reason_codes=[FrontDoorReasonCode.GENERATION_MISMATCH.value],
                    bundle_id=cur_bundle.bundle_id,
                    bundle_generation=cur_bundle.generation,
                )
                return self._finalize_result(
                    t0=t0,
                    decision=dec,
                    request=request,
                    bundle=cur_bundle,
                    query_plan=cur_bundle.query_plan or plan,
                    shadow_mode=shadow_mode,
                )

        try:
            ans = self.answer_from_bundle(plan.raw_user_query or request.user_text, cur_bundle, request)
            validate_answer_support(
                ans,
                cur_bundle,
                allow_contact_reveal=bool(request.allow_contact_reveal),
                contact_rendered_deterministically=bool(cur_bundle.permitted_contact_refs),
            )
        except FrontDoorAnswerValidationError as exc:
            metrics = getattr(self.memory_service, "metrics", None)
            if metrics is not None:
                metrics.front_door_answer_rejected_reason_counts[exc.reason_code] = (
                    metrics.front_door_answer_rejected_reason_counts.get(exc.reason_code, 0) + 1
                )
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question="Could you clarify which saved record you mean?",
                policy_reason_codes=[exc.reason_code],
                bundle_id=cur_bundle.bundle_id,
                bundle_generation=cur_bundle.generation,
            )
            return self._finalize_result(
                t0=t0,
                decision=dec,
                request=request,
                bundle=cur_bundle,
                query_plan=cur_bundle.query_plan or plan,
                shadow_mode=shadow_mode,
            )

        metrics = getattr(self.memory_service, "metrics", None)
        if metrics is not None:
            metrics.front_door_deterministic_fastpath_total += 1
        codes = [FrontDoorReasonCode.DETERMINISTIC_FASTPATH.value]
        if cur_bundle.permitted_contact_refs and not request.allow_contact_reveal:
            codes.append(FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value)
        dec = FrontDoorDecision(
            disposition=FrontDoorDisposition.RESPOND,
            response_text=ans.text,
            memory_refs=list(ans.memory_refs),
            policy_reason_codes=codes,
            bundle_id=cur_bundle.bundle_id,
            bundle_generation=cur_bundle.generation,
            model_used=False,
        )
        return self._finalize_result(
            t0=t0,
            decision=dec,
            request=request,
            bundle=cur_bundle,
            query_plan=cur_bundle.query_plan or plan,
            answer=ans,
            shadow_mode=shadow_mode,
        )

    def evaluate_turn(
        self,
        request: FrontDoorRequest,
        *,
        state: Optional[Any] = None,
    ) -> FrontDoorResult:
        """Evaluate an eligible turn cleanly: controls -> query plan -> retrieve -> policy / bounded LLM."""
        t0 = time.monotonic()
        shadow_mode = (
            bool(request.shadow_mode)
            if request.shadow_mode is not None
            else (
                self.default_shadow_mode
                if self.default_shadow_mode is not None
                else front_door_shadow_enabled()
            )
        )
        allow_drafts = (
            bool(request.allow_drafts)
            if request.allow_drafts is not None
            else (
                self.default_allow_drafts
                if self.default_allow_drafts is not None
                else front_door_allow_drafts()
            )
        )
        det_fastpath = (
            bool(request.deterministic_fastpath)
            if request.deterministic_fastpath is not None
            else (
                self.default_deterministic_fastpath
                if self.default_deterministic_fastpath is not None
                else front_door_deterministic_fastpath()
            )
        )
        max_tokens = request.max_tokens if request.max_tokens is not None else front_door_max_tokens()
        timeout_ms = request.timeout_ms if request.timeout_ms is not None else front_door_timeout_ms()

        eff_retention = request.retention_mode
        eff_principal = self._effective_principal(request.principal, eff_retention)
        eff_req = request.model_copy(update={"principal": eff_principal})

        # 1. Control precedence: honor already-executed control receipt OR run deterministic controls first.
        ctrl_receipt: Optional[ControlReceipt] = request.control_receipt
        ctrl_proposal = request.control_proposal
        if ctrl_receipt is None and self.memory_service is not None:
            det_ctrl = deterministic_parse_controls_and_explicit_saves(request.user_text)
            if det_ctrl is not None and det_ctrl.control_kind != "none":
                ctrl_receipt, ctrl_proposal = self.memory_service.interpret_turn_controls(
                    eff_principal,
                    conversation_id=request.conversation_id or "front_door",
                    message_pos=request.message_pos or 1,
                    user_message=request.user_text,
                    recent_turns=request.recent_turns,
                )
                eff_req = eff_req.model_copy(
                    update={"control_receipt": ctrl_receipt, "control_proposal": ctrl_proposal}
                )

        if ctrl_receipt is not None:
            if getattr(ctrl_receipt, "temporary_session", False):
                eff_retention = "temporary"
                eff_principal = self._effective_principal(eff_principal, "temporary")
                eff_req = eff_req.model_copy(
                    update={"principal": eff_principal, "retention_mode": "temporary"}
                )
            elif getattr(ctrl_receipt, "no_save_active", False) and eff_retention == "normal":
                eff_retention = "no_save"
                eff_req = eff_req.model_copy(update={"retention_mode": "no_save"})

            has_task = bool(
                ctrl_proposal is not None and getattr(ctrl_proposal, "has_task_component", False)
            )
            if getattr(ctrl_receipt, "status", "") == "clarification_required":
                dec = FrontDoorDecision(
                    disposition=FrontDoorDisposition.CLARIFY,
                    clarification_question=ctrl_receipt.reply_text,
                    policy_reason_codes=[FrontDoorReasonCode.CONTROL_PRECEDENCE.value],
                )
                return self._finalize_result(
                    t0=t0,
                    decision=dec,
                    request=eff_req,
                    bundle=None,
                    query_plan=None,
                    shadow_mode=shadow_mode,
                )
            if not has_task:
                dec = FrontDoorDecision(
                    disposition=FrontDoorDisposition.RESPOND,
                    response_text=ctrl_receipt.reply_text,
                    policy_reason_codes=[FrontDoorReasonCode.CONTROL_PRECEDENCE.value],
                )
                return self._finalize_result(
                    t0=t0,
                    decision=dec,
                    request=eff_req,
                    bundle=None,
                    query_plan=None,
                    shadow_mode=shadow_mode,
                )

        if len(request.user_text) > min(12000, max(1, request.input_budget_tokens) * 6):
            return self._finalize_result(
                t0=t0,
                decision=FrontDoorDecision(
                    disposition=FrontDoorDisposition.CLARIFY,
                    clarification_question="Please shorten the request so I can process it safely.",
                    policy_reason_codes=[FrontDoorReasonCode.OUT_OF_FRONT_DOOR_BUDGET.value],
                ),
                request=eff_req,
                bundle=None,
                query_plan=None,
                shadow_mode=shadow_mode,
            )

        # 2. Build typed query plan (combines clarifying reply with base_plan when waiting for human),
        #    then derive host route & intent hints from effective raw query.
        base_plan = getattr(state, "active_memory_query_plan", None) if state is not None else None
        plan = build_memory_query_plan(
            MemoryTurnRequest(
                principal=eff_principal,
                task_id=request.task_id or request.conversation_id or "",
                turn_id=request.turn_id or str(request.message_pos),
                raw_user_text=request.user_text,
                recent_turns=request.recent_turns,
                current_objective=request.current_objective,
                control_proposal=ctrl_proposal,
                requested_purpose="planning",
                retention_mode=eff_retention,
                is_waiting_for_human=request.is_waiting_for_human,
                base_query_plan=base_plan,
                allowed_context_kinds=request.allowed_context_kinds,
                temporal_filter=request.temporal_filter,
                include_history=request.include_history,
                semantic_mode=request.semantic_mode,
                token_budget=request.bundle_token_budget,
            )
        )
        effective_text = plan.raw_user_query or request.user_text
        route_hints = classify_route_hints(effective_text, allow_drafts=allow_drafts)
        intent_hints = infer_memory_intent(effective_text)
        memory_needed_for_action = bool(plan.target_entities or plan.target_predicates or plan.required_slots)
        if not intent_hints.is_memory_question and not memory_needed_for_action:
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.HANDOFF,
                handoff_reason="Request is not a memory-only turn.",
                required_capabilities=list(route_hints.required_capabilities) or ["main"],
                policy_reason_codes=list(route_hints.reason_codes),
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=None, query_plan=plan,
                shadow_mode=shadow_mode,
            )
        if (
            route_hints.has_external_action
            or route_hints.needs_fresh_info
            or route_hints.needs_browser
            or route_hints.needs_desktop
            or route_hints.is_multi_step
        ) and not memory_needed_for_action:
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.HANDOFF,
                handoff_reason="Request requires MainAgent planning or an external capability.",
                required_capabilities=list(route_hints.required_capabilities) or ["main"],
                policy_reason_codes=list(route_hints.reason_codes),
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=None, query_plan=plan,
                shadow_mode=shadow_mode,
            )
        requested_purpose = "memory_lookup" if route_hints.is_memory_lookup else "planning"
        if requested_purpose != plan.purpose:
            plan = build_memory_query_plan(
                MemoryTurnRequest(
                    principal=eff_principal,
                    task_id=request.task_id or request.conversation_id or "",
                    turn_id=request.turn_id or str(request.message_pos),
                    raw_user_text=request.user_text,
                    recent_turns=request.recent_turns,
                    current_objective=request.current_objective,
                    control_proposal=ctrl_proposal,
                    requested_purpose=requested_purpose,
                    retention_mode=eff_retention,
                    is_waiting_for_human=request.is_waiting_for_human,
                    base_query_plan=base_plan,
                    allowed_context_kinds=request.allowed_context_kinds,
                    temporal_filter=request.temporal_filter,
                    include_history=request.include_history,
                    semantic_mode=request.semantic_mode,
                    token_budget=request.bundle_token_budget,
                )
            )
        if effective_text != eff_req.user_text:
            eff_req = eff_req.model_copy(
                update={
                    "user_text": effective_text,
                    "current_objective": eff_req.current_objective or effective_text,
                }
            )

        # 3. Retrieve authorized bundle via existing MemoryService.
        bundle = self._retrieve_bundle(plan, eff_req)
        eff_plan = bundle.query_plan or plan

        # 4. Fail closed on unavailable retrieval for non-actionable queries.
        if bundle.unavailable:
            if (
                route_hints.has_external_action
                or route_hints.needs_fresh_info
                or route_hints.needs_browser
                or route_hints.needs_desktop
            ):
                dec = FrontDoorDecision(
                    disposition=FrontDoorDisposition.HANDOFF,
                    handoff_reason="Memory retrieval is unavailable; handing actionable task to MainAgent.",
                    required_capabilities=list(route_hints.required_capabilities) or ["main"],
                    policy_reason_codes=list(
                        dict.fromkeys([*route_hints.reason_codes, FrontDoorReasonCode.MEMORY_DB_UNAVAILABLE.value])
                    ),
                    bundle_id=bundle.bundle_id,
                    bundle_generation=bundle.generation,
                )
            else:
                dec = FrontDoorDecision(
                    disposition=FrontDoorDisposition.CLARIFY,
                    clarification_question=(
                        "Personal memory storage is temporarily unavailable; please try again or provide the details directly."
                    ),
                    policy_reason_codes=[FrontDoorReasonCode.MEMORY_DB_UNAVAILABLE.value],
                    bundle_id=bundle.bundle_id,
                    bundle_generation=bundle.generation,
                )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        # 5. Deterministic external-action / non-memory handoff (never calls front_door LLM).
        if (
            route_hints.has_external_action
            or route_hints.needs_fresh_info
            or route_hints.needs_browser
            or route_hints.needs_desktop
            or route_hints.is_multi_step
            or (route_hints.is_draft_request and not allow_drafts)
        ):
            caps: List[FrontDoorCapability] = list(route_hints.required_capabilities) or ["main"]
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.HANDOFF,
                handoff_reason="Request requires MainAgent planning or external capability execution.",
                required_capabilities=caps,
                missing_slots=list(bundle.missing_slots),
                conflict_refs=[
                    (f.memory_id, f.revision)
                    for f in list(bundle.facts) + list(bundle.preferences)
                    if any(f.memory_id in cn.candidate_memory_ids for cn in bundle.conflicts)
                ],
                policy_reason_codes=list(route_hints.reason_codes),
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        # 6. Deterministic fast path (exact slots, single fact, graph + contact lookup).
        if det_fastpath:
            fast_res = self._try_deterministic_answer(
                bundle, eff_plan, eff_req, intent_hints, route_hints, t0=t0, shadow_mode=shadow_mode
            )
            if fast_res is not None:
                return fast_res

        # 7. Deterministic conflict / incomplete traversal / guest-temporary guard before calling LLM.
        if bundle.conflicts:
            conflict_desc = "; ".join(c.description for c in bundle.conflicts)
            conflict_refs = [
                (f.memory_id, f.revision)
                for f in list(bundle.facts) + list(bundle.preferences)
                if any(f.memory_id in cn.candidate_memory_ids for cn in bundle.conflicts)
            ]
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question=conflict_desc or "Conflicting saved memories found; please clarify.",
                conflict_refs=conflict_refs,
                missing_slots=list(bundle.missing_slots),
                policy_reason_codes=[FrontDoorReasonCode.AMBIGUOUS_IDENTITY_OR_CONFLICT.value],
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        if (bundle.traversal_incomplete or bundle.missing_slots) and intent_hints.is_memory_question:
            reason = "; ".join(bundle.incomplete_reasons) or (
                f"Missing required memory details: {', '.join(bundle.missing_slots)}"
                if bundle.missing_slots
                else "Memory lookup was incomplete."
            )
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question=reason,
                missing_slots=list(bundle.missing_slots),
                policy_reason_codes=[
                    FrontDoorReasonCode.TRAVERSAL_INCOMPLETE.value
                    if bundle.traversal_incomplete
                    else FrontDoorReasonCode.MISSING_REQUIRED_SLOT.value
                ],
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        if (
            eff_principal.is_guest or eff_principal.temporary_session or eff_retention == "temporary"
        ) and intent_hints.is_memory_question:
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question="Personal memory cannot be read during guest or temporary sessions.",
                policy_reason_codes=[FrontDoorReasonCode.GUEST_OR_TEMP_RESTRICTED.value],
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        # 8. Bounded single front_door LLM call (if configured) -> host policy + generation validation.
        if self.front_door_llm is not None:
            policy_ctx = FrontDoorPolicyContext(
                owner_id=eff_principal.owner_id,
                workspace_id=eff_principal.workspace_id,
                retention_mode=eff_retention,
                is_guest=eff_principal.is_guest,
                temporary_session=eff_principal.temporary_session,
                allow_drafts=allow_drafts,
                allow_contact_reveal=bool(eff_req.allow_contact_reveal),
                external_action_detected=route_hints.has_external_action,
                fresh_info_detected=route_hints.needs_fresh_info,
                required_capabilities_hint=list(route_hints.required_capabilities),
                max_output_tokens=max_tokens,
                timeout_ms=timeout_ms,
            )
            metrics = getattr(self.memory_service, "metrics", None)
            if metrics is not None:
                metrics.front_door_model_calls_total += 1
                metrics.model_calls += 1

            tokens = 0
            try:
                proposal, tokens = self.front_door_llm.decide(effective_text, bundle, policy_ctx)
                assert isinstance(proposal, FrontDoorModelOutput)
            except TimeoutError:
                if metrics is not None:
                    metrics.front_door_fallback_total += 1
                dec = FrontDoorDecision(
                    disposition=(
                        FrontDoorDisposition.HANDOFF
                        if (route_hints.has_external_action or (not intent_hints.is_memory_question and not route_hints.is_draft_request))
                        else FrontDoorDisposition.CLARIFY
                    ),
                    handoff_reason=(
                        "FrontDoor model timed out; handing actionable request to MainAgent."
                        if (not intent_hints.is_memory_question and not route_hints.is_draft_request)
                        else None
                    ),
                    clarification_question=(
                        "Memory lookup timed out; please try again or clarify."
                        if (intent_hints.is_memory_question or route_hints.is_draft_request)
                        else None
                    ),
                    policy_reason_codes=[FrontDoorReasonCode.FRONT_DOOR_TIMEOUT.value],
                    bundle_id=bundle.bundle_id,
                    bundle_generation=bundle.generation,
                    model_used=True,
                    model_name=getattr(self.front_door_llm, "model_name", None),
                )
                return self._finalize_result(
                    t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, tokens_used=tokens, shadow_mode=shadow_mode
                )
            except Exception as exc:
                if metrics is not None:
                    metrics.front_door_invalid_model_output_total += 1
                    metrics.front_door_fallback_total += 1
                dec = FrontDoorDecision(
                    disposition=(
                        FrontDoorDisposition.CLARIFY
                        if (intent_hints.is_memory_question or route_hints.is_draft_request)
                        else FrontDoorDisposition.HANDOFF
                    ),
                    handoff_reason=(
                        None
                        if (intent_hints.is_memory_question or route_hints.is_draft_request)
                        else f"FrontDoor model unavailable ({type(exc).__name__}); handing off to MainAgent."
                    ),
                    clarification_question=(
                        "Could you clarify or rephrase your memory question?"
                        if (intent_hints.is_memory_question or route_hints.is_draft_request)
                        else None
                    ),
                    policy_reason_codes=[FrontDoorReasonCode.INVALID_MODEL_OUTPUT.value],
                    bundle_id=bundle.bundle_id,
                    bundle_generation=bundle.generation,
                    model_used=True,
                    model_name=getattr(self.front_door_llm, "model_name", None),
                )
                return self._finalize_result(
                    t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, tokens_used=tokens, shadow_mode=shadow_mode
                )

            dec = enforce_front_door_policy(
                proposal,
                bundle,
                eff_req,
                allow_drafts=allow_drafts,
                allow_contact_reveal=bool(eff_req.allow_contact_reveal),
                max_output_tokens=max_tokens,
                model_name=getattr(self.front_door_llm, "model_name", None),
                route_hints=route_hints,
            )
            if metrics is not None:
                for code in dec.policy_reason_codes:
                    if code in {
                        FrontDoorReasonCode.UNSUPPORTED_CLAIM.value,
                        FrontDoorReasonCode.UNVERIFIED_MEMORY_REF.value,
                        FrontDoorReasonCode.CONTACT_DISCLOSURE_RESTRICTED.value,
                        FrontDoorReasonCode.INVALID_MODEL_OUTPUT.value,
                    }:
                        metrics.front_door_answer_rejected_reason_counts[code] = (
                            metrics.front_door_answer_rejected_reason_counts.get(code, 0) + 1
                        )
                if FrontDoorReasonCode.UNSUPPORTED_CLAIM.value in dec.policy_reason_codes:
                    metrics.front_door_unsupported_claim_total += 1

            # Generation revalidation before returning model answer (Plan §8.7).
            if dec.disposition == FrontDoorDisposition.RESPOND:
                cur_bundle = bundle
                if not self._bundle_generations_current(cur_bundle, eff_principal):
                    if metrics is not None:
                        metrics.front_door_bundle_generation_mismatch_total += 1
                    cur_bundle = self._retrieve_bundle(eff_plan, eff_req)
                    if not self._bundle_generations_current(cur_bundle, eff_principal):
                        dec = FrontDoorDecision(
                            disposition=FrontDoorDisposition.CLARIFY,
                            clarification_question=(
                                "Your saved memory changed while preparing the answer; please try again."
                            ),
                            policy_reason_codes=[FrontDoorReasonCode.GENERATION_MISMATCH.value],
                            bundle_id=cur_bundle.bundle_id,
                            bundle_generation=cur_bundle.generation,
                            model_used=True,
                            model_name=dec.model_name,
                        )
                        return self._finalize_result(
                            t0=t0,
                            decision=dec,
                            request=eff_req,
                            bundle=cur_bundle,
                            query_plan=cur_bundle.query_plan or eff_plan,
                            tokens_used=tokens,
                            shadow_mode=shadow_mode,
                        )
                    # Re-validate model output against refreshed bundle (fails closed if any ref became stale/deleted).
                    dec = enforce_front_door_policy(
                        proposal,
                        cur_bundle,
                        eff_req,
                        allow_drafts=allow_drafts,
                        allow_contact_reveal=bool(eff_req.allow_contact_reveal),
                        max_output_tokens=max_tokens,
                        model_name=getattr(self.front_door_llm, "model_name", None),
                        route_hints=route_hints,
                    )
                    bundle = cur_bundle
                    eff_plan = cur_bundle.query_plan or eff_plan

            answer_obj = (
                MemoryAnswer(text=dec.response_text or "", memory_refs=list(dec.memory_refs))
                if dec.disposition == FrontDoorDisposition.RESPOND
                else None
            )
            return self._finalize_result(
                t0=t0,
                decision=dec,
                request=eff_req,
                bundle=bundle,
                query_plan=eff_plan,
                answer=answer_obj,
                tokens_used=tokens,
                shadow_mode=shadow_mode,
            )

        # 9. Fail-closed fallback when no front_door LLM is configured:
        has_any_evidence = bool(
            bundle.facts or bundle.preferences or bundle.relation_paths or bundle.permitted_contact_refs
        )
        if intent_hints.is_memory_question and not has_any_evidence:
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question="No matching personal memory is saved for that request.",
                policy_reason_codes=[FrontDoorReasonCode.NO_MATCHING_MEMORY.value],
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        if intent_hints.is_memory_question and has_any_evidence:
            # Summarize bounded records only if unambiguous; otherwise hand off cleanly or ask clarification.
            dec = FrontDoorDecision(
                disposition=FrontDoorDisposition.CLARIFY,
                clarification_question=(
                    "Could you narrow down which specific saved preference or fact you would like me to check?"
                ),
                policy_reason_codes=[FrontDoorReasonCode.MISSING_REQUIRED_SLOT.value],
                bundle_id=bundle.bundle_id,
                bundle_generation=bundle.generation,
            )
            return self._finalize_result(
                t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
            )

        dec = FrontDoorDecision(
            disposition=FrontDoorDisposition.HANDOFF,
            handoff_reason="Non-memory request handed off to MainAgent.",
            required_capabilities=["main"],
            policy_reason_codes=list(route_hints.reason_codes),
            bundle_id=bundle.bundle_id,
            bundle_generation=bundle.generation,
        )
        return self._finalize_result(
            t0=t0, decision=dec, request=eff_req, bundle=bundle, query_plan=eff_plan, shadow_mode=shadow_mode
        )
