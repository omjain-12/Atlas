import re
from typing import Any, Dict, List, Optional, Set, Tuple

from capabilities.runtime_flags import flag_enabled

from .agent_state import (
    AgentState,
    AgentType,
    ExecutionContract,
    HumanInterventionKind,
    HumanInterventionRequest,
    StepBudget,
    TaskStep,
    TaskStepStatus,
)
from .context import MainContextManager
from .llm import MainLLMEngine, MainLLMResponseType
from .tracer import record_event

_TERMINAL_STEP_STATUSES = {
    TaskStepStatus.COMPLETED,
    TaskStepStatus.FAILED,
    TaskStepStatus.SKIPPED,
    TaskStepStatus.CANCELLED,
    TaskStepStatus.BLOCKED,
}
_MUTATION_RE = re.compile(
    r"\b(create|save|edit|update|upload|insert|submit|send|draft|delete|move|write|export|schedule|book)\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.IGNORECASE)
_TIMEZONE_RE = re.compile(r"\b([A-Z][a-z]+/[A-Za-z_]+|UTC(?:[+-]\d+)?)\b")


class MainPlanner:

    @staticmethod
    def _build_step_contract(
        step: TaskStep,
        state: AgentState,
        raw_step: Optional[Dict[str, Any]] = None,
    ) -> ExecutionContract:
        raw = raw_step or {}
        combined = " ".join(
            [
                step.description,
                step.expected_outcome,
                *step.instructions,
                *step.constraints,
            ]
        )
        all_text = " ".join([state.task.objective, *state.task.requirements, *state.task.constraints, combined])
        urls = list(dict.fromkeys(_URL_RE.findall(combined) or _URL_RE.findall(all_text)))
        tz_matches = _TIMEZONE_RE.findall(all_text)
        target_scope: Dict[str, Any] = dict(raw.get("target_scope") or {})
        if urls and "url" not in target_scope:
            target_scope["url"] = urls[0]
        if tz_matches and "timezone" not in target_scope:
            target_scope["timezone"] = tz_matches[0]
        if re.search(r"\b(calendar|event|recurrence|occurrence)\b", all_text, re.IGNORECASE):
            target_scope.setdefault("domain", "calendar")
            if re.search(r"\b(weekly|daily|monthly|recurrence)\b", all_text, re.IGNORECASE):
                target_scope.setdefault("recurrence_required", True)

        mutating_ops = [str(m) for m in (raw.get("mutating_operations") or []) if m]
        if not mutating_ops:
            mutating_ops = sorted({m.lower() for m in _MUTATION_RE.findall(step.description)})
        if step.agent_type == AgentType.MAIN:
            mutating_ops = []

        permitted = [str(p) for p in (raw.get("permitted_changes") or []) if p]
        if not permitted:
            permitted = [
                c.strip()
                for c in (*state.task.constraints, *step.constraints)
                if isinstance(c, str) and c.strip()
            ][:8]

        required_fields = [str(f) for f in (raw.get("required_fields") or []) if f]
        optional_fields = [str(f) for f in (raw.get("optional_fields") or []) if f]
        if not required_fields:
            col_match = re.search(
                r"\bwith\s+([A-Z][A-Za-z0-9_]*(?:\s*,\s*[A-Z][A-Za-z0-9_]*){1,10})\b",
                all_text,
            )
            if col_match:
                required_fields = [part.strip() for part in col_match.group(1).split(",") if part.strip()]

        is_heavy = bool(
            re.search(r"\b(compare|collect|extract|import|calendar|workbook|spreadsheet|report|pack)\b", combined, re.IGNORECASE)
        )
        rem_budget = max(30.0, float(state.max_time_seconds) - state.active_elapsed_seconds())
        default_wall = min(rem_budget, 300.0 if is_heavy else 120.0)
        budget = StepBudget(
            max_wall_seconds=float((raw.get("budget") or {}).get("max_wall_seconds") or default_wall),
            max_model_calls=int((raw.get("budget") or {}).get("max_model_calls") or (40 if is_heavy else 25)),
            max_recovery_attempts=int((raw.get("budget") or {}).get("max_recovery_attempts") or step.max_retries),
        )
        missing_details = [str(x) for x in (raw.get("missing_essential_details") or []) if x]
        return ExecutionContract(
            objective=step.description,
            required_fields=required_fields,
            optional_fields=optional_fields,
            target_scope=target_scope,
            permitted_changes=permitted,
            mutating_operations=mutating_ops,
            completion_condition=step.expected_outcome or step.description,
            verification_rule=str(raw.get("verification_rule") or step.expected_outcome or "Verify observed evidence and constraints"),
            budget=budget,
            partial_result_policy=str(raw.get("partial_result_policy") or "preserve_valid"),
            missing_essential_details=missing_details,
        )

    @staticmethod
    def _attach_contracts(
        steps: List[TaskStep],
        state: AgentState,
        raw_steps: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        if not flag_enabled("ATLAS_EXEC_CONTRACT_ENABLED", True):
            return
        raw_by_idx = raw_steps or []
        for idx, step in enumerate(steps):
            raw = raw_by_idx[idx] if idx < len(raw_by_idx) and isinstance(raw_by_idx[idx], dict) else None
            if step.contract is None:
                step.contract = MainPlanner._build_step_contract(step, state, raw)

    @staticmethod
    def _inherit_operation_keys(new_steps: List[TaskStep], prior_steps: List[TaskStep]) -> None:
        """Preserve retry accounting when a replan replaces an uncompleted step on the same target."""
        prior_candidates = [
            s for s in prior_steps
            if s.status in {TaskStepStatus.FAILED, TaskStepStatus.BLOCKED, TaskStepStatus.PENDING}
        ]
        for step in new_steps:
            norm_desc = " ".join(step.description.casefold().split())
            step_urls = set(_URL_RE.findall(step.description))
            for prev in prior_candidates:
                if prev.agent_type != step.agent_type:
                    continue
                prev_desc = " ".join(prev.description.casefold().split())
                prev_urls = set(_URL_RE.findall(prev.description))
                if norm_desc == prev_desc or (step_urls and step_urls == prev_urls):
                    if prev.operation_key:
                        step.operation_key = prev.operation_key
                    break

    @staticmethod
    def _request_clarification(state: AgentState, reason: str, question: str) -> None:
        state.pending_human_request = HumanInterventionRequest(
            source_agent=AgentType.MAIN,
            kind=HumanInterventionKind.INPUT_REQUIRED,
            reason=reason,
            prompt=question,
            options=["Provide Input", "Cancel"],
        )
        state.human_intervention_reason = question
        record_event("PLANNING", "clarification_requested", question=question)

    @staticmethod
    def _needs_pre_parse_clarification(state: AgentState, data: Dict[str, Any]) -> bool:
        if not data.get("needs_clarification"):
            return False
        question = str(data.get("clarification_question") or "Please provide additional details to proceed.")
        MainPlanner._request_clarification(state, "Clarification required before planning.", question)
        return True

    @staticmethod
    def _needs_missing_details_clarification(state: AgentState, steps: List[TaskStep]) -> bool:
        missing_step = next(
            (s for s in steps if s.contract and s.contract.mutating_operations and s.contract.missing_essential_details),
            None,
        )
        if missing_step is None or missing_step.contract is None:
            return False
        details = ", ".join(missing_step.contract.missing_essential_details)
        question = f"Before performing '{missing_step.description}', please provide the missing details: {details}."
        MainPlanner._request_clarification(
            state,
            "Missing essential parameters before consequential write.",
            question,
        )
        return True

    @staticmethod
    def _attach_memory_refs_from_bundle(steps: List[TaskStep], state: AgentState) -> None:
        bundle = getattr(state, "ephemeral_memory_bundle", None)
        if bundle is None:
            for step in steps:
                step.requested_memory_refs = []
            return
        valid_refs = set(getattr(bundle, "dependency_ids", None) or [])
        ref_predicates: Dict[Tuple[str, int], str] = {}
        for pref in getattr(bundle, "preferences", None) or []:
            ref_predicates[(pref.memory_id, pref.revision)] = pref.predicate or ""
        for fact in getattr(bundle, "facts", None) or []:
            ref_predicates[(fact.memory_id, fact.revision)] = fact.predicate or ""
        for cref in getattr(bundle, "permitted_contact_refs", None) or []:
            ref_predicates[(cref.memory_id, cref.revision)] = cref.predicate or ""
        for rp in getattr(bundle, "relation_paths", None) or []:
            for ref in rp.memory_refs:
                ref_predicates.setdefault(ref, rp.predicate or "")
        for step in steps:
            if not step.requested_memory_refs:
                continue
            filtered = [ref for ref in step.requested_memory_refs if ref in valid_refs]
            step.requested_memory_refs = filtered
            if filtered and not step.memory_purpose:
                low = step.description.lower()
                if any(tok in low for tok in ("draft", "email", "message", "compose", "reply", "mail")):
                    step.memory_purpose = "draft_email"
                else:
                    step.memory_purpose = "task_execution"
            if filtered and not step.allowed_memory_fields:
                is_contact_purpose = any(
                    kw in (step.memory_purpose or "").lower()
                    for kw in ("draft", "email", "compose", "contact", "message", "lookup", "address", "call")
                )
                derived: List[str] = []
                for ref in filtered:
                    pred = ref_predicates.get(ref, "")
                    if not pred:
                        continue
                    if pred.startswith("contact.") and not is_contact_purpose:
                        continue
                    if pred not in derived:
                        derived.append(pred)
                step.allowed_memory_fields = derived

    @staticmethod
    def _check_memory_clarifications(state: AgentState) -> bool:
        bundle = getattr(state, "ephemeral_memory_bundle", None)
        if bundle is None:
            return False
        conflicts = getattr(bundle, "conflicts", None) or []
        if conflicts:
            desc = "; ".join(c.description for c in conflicts[:2])
            MainPlanner._request_clarification(
                state,
                "Conflicting memory values detected.",
                f"I found conflicting saved information ({desc}). Which one should I use?",
            )
            return True
        missing = getattr(bundle, "missing_information", None) or []
        incomplete_reasons = getattr(bundle, "incomplete_reasons", None) or []
        traversal_incomplete = bool(getattr(bundle, "traversal_incomplete", False))
        ambig = [
            m
            for m in [*missing, *incomplete_reasons]
            if re.search(r"\b(?:multiple|ambiguous|traversal_incomplete)\b", m, re.IGNORECASE)
        ]
        if traversal_incomplete or ambig:
            detail = ambig[0] if ambig else "Graph traversal could not safely resolve all relationships."
            MainPlanner._request_clarification(
                state,
                "Ambiguous or incomplete memory match.",
                f"{detail} Please clarify before I proceed.",
            )
            return True
        return False

    @staticmethod
    def create_plan(state: AgentState) -> List[TaskStep]:
        if MainPlanner._check_memory_clarifications(state):
            return []
        prompt = MainContextManager.build_planning_prompt(state)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )

        if response.is_error() or not response.data:
            err = response.reason or response.raw or "Planning LLM call failed."
            state.errors.append(err)
            record_event("PLANNING", "plan_failed", error=err)
            return []

        if MainPlanner._needs_pre_parse_clarification(state, response.data):
            return []

        validation_errors: List[str] = []
        steps = MainPlanner._parse_steps(response.data, validation_errors=validation_errors)
        validation_errors.extend(MainPlanner.validate_plan(steps))
        if validation_errors:
            error = "Invalid execution plan: " + "; ".join(dict.fromkeys(validation_errors))
            state.errors.append(error)
            record_event("PLANNING", "plan_rejected", errors=list(dict.fromkeys(validation_errors)))
            return []
        MainPlanner._attach_contracts(steps, state, response.data.get("steps"))
        MainPlanner._attach_memory_refs_from_bundle(steps, state)
        if MainPlanner._needs_missing_details_clarification(state, steps):
            return []
        record_event("PLANNING", "plan_created", steps=steps)
        return steps

    @staticmethod
    def plan_continuation(state: AgentState, follow_up: str) -> List[TaskStep]:
        preserved = [
            step for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        ]
        if MainPlanner._check_memory_clarifications(state):
            return preserved
        prompt = MainContextManager.build_continuation_planning_prompt(state, follow_up)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )
        if response.is_error() or not response.data:
            err = response.reason or response.raw or "Continuation planning failed."
            state.errors.append(err)
            record_event("PLANNING", "plan_failed", error=err)
            return preserved

        if MainPlanner._needs_pre_parse_clarification(state, response.data):
            return preserved

        validation_errors: List[str] = []
        new_steps = MainPlanner._parse_steps(
            response.data,
            reserved_ids={s.id for s in preserved},
            valid_external_ids={s.id for s in preserved},
            validation_errors=validation_errors,
        )
        validation_errors.extend(MainPlanner.validate_plan(preserved + new_steps))
        if validation_errors:
            uniq_errors = list(dict.fromkeys(validation_errors))
            state.errors.append("Invalid continuation plan: " + "; ".join(uniq_errors))
            record_event("PLANNING", "continuation_rejected", errors=uniq_errors)
            return preserved
        MainPlanner._attach_contracts(new_steps, state, response.data.get("steps"))
        MainPlanner._attach_memory_refs_from_bundle(new_steps, state)
        if MainPlanner._needs_missing_details_clarification(state, new_steps):
            return preserved
        record_event("PLANNING", "continuation_planned", new_steps=new_steps)
        return preserved + new_steps

    @staticmethod
    def replan(state: AgentState, reason: str, diagnostics: str = "") -> Optional[List[TaskStep]]:
        state.replan_count += 1
        if state.replan_count > state.max_replans:
            record_event("PLANNING", "replan_budget_exhausted", reason=reason)
            return None

        preserved = [
            step for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        ]
        prompt = MainContextManager.build_replan_prompt(state, reason, diagnostics=diagnostics)
        response = MainLLMEngine.decide(
            prompt,
            MainLLMResponseType.PLAN,
            role="planning",
            token_usage=state.token_usage,
        )
        if response.is_error() or not response.data:
            record_event("PLANNING", "replan_failed", reason=reason, error=response.reason)
            return None

        if MainPlanner._needs_pre_parse_clarification(state, response.data):
            return preserved

        validation_errors: List[str] = []
        new_steps = MainPlanner._parse_steps(
            response.data,
            reserved_ids={s.id for s in preserved},
            valid_external_ids={s.id for s in preserved},
            validation_errors=validation_errors,
        )
        validation_errors.extend(MainPlanner.validate_plan(preserved + new_steps))
        if validation_errors:
            record_event("PLANNING", "replan_rejected", reason=reason, errors=list(dict.fromkeys(validation_errors)))
            return None
        if not new_steps:
            return None
        MainPlanner._inherit_operation_keys(new_steps, state.plan)
        MainPlanner._attach_contracts(new_steps, state, response.data.get("steps"))
        MainPlanner._attach_memory_refs_from_bundle(new_steps, state)
        if MainPlanner._needs_missing_details_clarification(state, new_steps):
            return preserved
        record_event("PLANNING", "replanned", reason=reason, new_steps=new_steps)
        return preserved + new_steps

    @staticmethod
    def get_ready_steps(state: AgentState) -> List[TaskStep]:
        completed_ids = {
            step.id for step in state.plan
            if step.status in {TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED}
        }
        return [
            step for step in state.plan
            if step.status == TaskStepStatus.PENDING
            and all(dep in completed_ids for dep in step.dependencies)
        ]

    @staticmethod
    def validate_plan(steps: List[TaskStep]) -> List[str]:
        """Return graph errors without mutating or dispatching the plan."""
        errors: List[str] = []
        ids = [step.id for step in steps]
        seen: Set[str] = set()
        for step in steps:
            if not step.id:
                errors.append("step has an empty ID")
            elif step.id in seen:
                errors.append(f"duplicate step ID: {step.id}")
            seen.add(step.id)
            if not isinstance(step.agent_type, AgentType):
                errors.append(f"unknown agent for step {step.id}: {step.agent_type}")
            for dependency in step.dependencies:
                if dependency == step.id:
                    errors.append(f"step {step.id} depends on itself")
                elif dependency not in ids:
                    errors.append(f"step {step.id} references unknown dependency: {dependency}")

        adjacency = {step.id: [dep for dep in step.dependencies if dep in seen] for step in steps}
        visiting: Set[str] = set()
        visited: Set[str] = set()

        def visit(step_id: str) -> None:
            if step_id in visiting:
                errors.append(f"dependency cycle includes step: {step_id}")
                return
            if step_id in visited:
                return
            visiting.add(step_id)
            for dependency in adjacency.get(step_id, []):
                visit(dependency)
            visiting.remove(step_id)
            visited.add(step_id)

        for step_id in adjacency:
            visit(step_id)
        return list(dict.fromkeys(errors))

    @staticmethod
    def all_steps_terminal(state: AgentState) -> bool:
        if not state.plan:
            return False
        return all(step.status in _TERMINAL_STEP_STATUSES for step in state.plan)

    @staticmethod
    def has_failed_steps(state: AgentState) -> bool:
        return any(step.status == TaskStepStatus.FAILED for step in state.plan)

    @staticmethod
    def _parse_bool(value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes"}:
                return True
            if lowered in {"false", "0", "no", ""}:
                return False
        return bool(value)

    @staticmethod
    def _parse_dependencies(raw: Dict[str, Any]) -> List[str]:
        raw_deps = raw.get("dependencies")
        if raw_deps is None:
            raw_deps = raw.get("depends_on")
        if isinstance(raw_deps, (str, int)):
            text = str(raw_deps).strip()
            return [text] if text else []
        if not isinstance(raw_deps, list):
            return []
        return [str(d).strip() for d in raw_deps if str(d).strip()]

    @staticmethod
    def _parse_steps(
        data: dict,
        reserved_ids: Optional[Set[str]] = None,
        valid_external_ids: Optional[Set[str]] = None,
        validation_errors: Optional[List[str]] = None,
    ) -> List[TaskStep]:
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            return []

        used_ids: Set[str] = set(reserved_ids or set())
        external_ids: Set[str] = set(valid_external_ids or set())
        staged: List[Tuple[TaskStep, List[str]]] = []
        new_id_remap: Dict[str, str] = {}

        for idx, raw in enumerate(raw_steps, start=1):
            if not isinstance(raw, dict):
                continue
            desc = str(raw.get("description") or "").strip()
            if not desc:
                continue

            raw_agent = str(raw.get("agent_type", "BROWSER")).upper()
            if raw_agent not in AgentType.__members__:
                if validation_errors is not None:
                    validation_errors.append(f"unknown agent type for step {idx}: {raw_agent}")
                continue
            agent_type = AgentType(raw_agent)

            raw_id = str(raw.get("id") or raw.get("step_id") or "").strip()
            if raw_id and raw_id in used_ids and validation_errors is not None:
                validation_errors.append(f"duplicate step ID: {raw_id}")
            step_id = raw_id or f"s{idx}"
            suffix = len(used_ids) + 1
            while not step_id or step_id in used_ids:
                step_id = f"s{suffix}"
                suffix += 1
            used_ids.add(step_id)
            if raw_id and raw_id not in external_ids and raw_id != step_id:
                new_id_remap.setdefault(raw_id, step_id)

            default_gui = agent_type != AgentType.MAIN
            requires_gui = MainPlanner._parse_bool(raw.get("requires_gui"), default_gui)
            if agent_type == AgentType.MAIN:
                requires_gui = False

            raw_refs = raw.get("requested_memory_refs") or []
            parsed_refs: List[Tuple[str, int]] = []
            if isinstance(raw_refs, list):
                for item in raw_refs:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        try:
                            parsed_refs.append((str(item[0]), int(item[1])))
                        except (TypeError, ValueError):
                            pass
            allowed_fields = [
                str(f).strip()
                for f in (raw.get("allowed_memory_fields") or [])
                if str(f).strip()
            ]
            step = TaskStep(
                id=step_id,
                description=desc,
                agent_type=agent_type,
                dependencies=[],
                instructions=[str(i) for i in (raw.get("instructions") or []) if i],
                constraints=[str(c) for c in (raw.get("constraints") or []) if c],
                expected_outcome=str(raw.get("expected_outcome") or "").strip(),
                requires_gui=requires_gui,
                requires_human_approval=MainPlanner._parse_bool(raw.get("requires_human_approval"), False),
                approval_prompt=raw.get("approval_prompt") or None,
                operation_key=str(raw.get("operation_key") or f"{agent_type.value}:{desc.casefold()}").strip(),
                requested_memory_refs=parsed_refs,
                memory_purpose=str(raw.get("memory_purpose") or "").strip(),
                allowed_memory_fields=allowed_fields,
                target_account=(str(raw.get("target_account")).strip() if raw.get("target_account") else None),
                target_origin=(str(raw.get("target_origin")).strip() if raw.get("target_origin") else None),
            )
            staged.append((step, MainPlanner._parse_dependencies(raw)))

        known_ids = external_ids | {step.id for step, _ in staged}
        parsed: List[TaskStep] = []
        for step, raw_deps in staged:
            seen: Set[str] = set()
            clean_deps: List[str] = []
            for dep in raw_deps:
                resolved = new_id_remap.get(dep, dep)
                if resolved in known_ids and resolved != step.id and resolved not in seen:
                    seen.add(resolved)
                    clean_deps.append(resolved)
                elif validation_errors is not None:
                    validation_errors.append(f"step {step.id} references unknown dependency: {dep}")
            step.dependencies = clean_deps
            parsed.append(step)
        return parsed
