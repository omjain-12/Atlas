"""Structured memory proposal adapter over Atlas's LLM configuration and pre-ingress control hints."""

from __future__ import annotations

import json
import re
from typing import Any, List, Optional, Protocol, Tuple

from .models import (
    ChatMessageContext,
    ExtractionProposal,
    LearningRuleRecord,
    ProposedAssertion,
    ProposedEdit,
    ProposedEntity,
    ProposedForget,
    ProposedLearningRule,
    ProposedNote,
    Qualifiers,
    ReconcileOutput,
)
from .registry import PREDICATE_REGISTRY, canonical_predicate
from .resolution import ResolutionSnapshot

_NO_SAVE_RE = re.compile(
    r"\b(?:don['’]t|do not|never)\s+(?:remember|save|store|record)\s+(?:this\s+)?(?:chat|conversation|session)\b",
    re.IGNORECASE,
)
_ONE_TURN_NO_SAVE_RE = re.compile(
    r"\b(?:don['’]t|do not)\s+(?:remember|save)\s+this\s+(?:turn|message)\b",
    re.IGNORECASE,
)
_TEMP_SESSION_RE = re.compile(
    r"\b(?:temporary\s+(?:chat|session)|incognito\s+(?:mode|session))\b",
    re.IGNORECASE,
)
_REMEMBER_CUE_RE = re.compile(
    r"\b(?:remember|save|store|keep\s+in\s+memory|note\s+that)\b",
    re.IGNORECASE,
)
_FORGET_RE = re.compile(
    r"\b(?:forget|delete|remove|erase)\b",
    re.IGNORECASE,
)
_INSPECT_RE = re.compile(
    r"\b(?:what\s+do\s+you\s+remember|show\s+(?:me\s+)?my\s+(?:saved\s+)?memor(?:y|ies)|list\s+my\s+memor(?:y|ies)|inspect\s+memor(?:y|ies))\b",
    re.IGNORECASE,
)
_GUEST_RE = re.compile(
    r"\b(?:borrowing|using)\s+(?:this|his|her|their|[A-Za-z]+['’]s)\s+account\b",
    re.IGNORECASE,
)
_NEVER_REMEMBER_TOPIC_RE = re.compile(
    r"\bnever\s+remember\s+(?:where\s+i\s+live|my\s+contacts?|my\s+emails?|my\s+phone|anything\s+about\s+([A-Za-z][A-Za-z ]+)|(.+?))\s*[.!?]?$",
    re.IGNORECASE,
)
_TASK_CUE_RE = re.compile(
    r"\b(?:draft|write|send|open|search|find|check|summarize|create|schedule|make|help|plan|email\s+to)\b",
    re.IGNORECASE,
)
_EXPLICIT_SAVE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:remember|save|store|note)\s+(?:that\s+)?(.+?)\s*[.!?]?\s*$",
    re.IGNORECASE,
)
_EXPLICIT_ASSIGNMENT_RE = re.compile(
    r"^(?:my\s+|i\s+)(?P<field>[a-z][a-z0-9 _-]{1,60}?)\s*(?:is|are|=)\s*(?P<value>.+)$",
    re.IGNORECASE,
)


class MemoryLLMProtocol(Protocol):
    """Protocol for structured memory control/extraction and gated reconciliation."""

    def extract_proposals(
        self,
        user_message: str,
        recent_turns: List[ChatMessageContext],
        active_rules: List[LearningRuleRecord],
        known_entity_names: List[str],
        source_time: str,
    ) -> Tuple[ExtractionProposal, int]: ...

    def reconcile(
        self,
        user_message: str,
        proposal: ExtractionProposal,
        snap: ResolutionSnapshot,
    ) -> Tuple[ReconcileOutput, int]: ...


def classify_ingress_control_hint(user_message: str) -> dict:
    """Zero-LLM pre-ingress classification so RetentionContext is safe before tracing."""
    text = (user_message or "").strip()
    no_save = bool(_NO_SAVE_RE.search(text))
    one_turn = bool(_ONE_TURN_NO_SAVE_RE.search(text))
    temporary = bool(_TEMP_SESSION_RE.search(text))
    is_guest = bool(_GUEST_RE.search(text))
    has_forget = bool(_FORGET_RE.search(text))
    has_inspect = bool(_INSPECT_RE.search(text))
    return {
        "no_save": no_save,
        "one_turn_no_save": one_turn,
        "temporary_session": temporary,
        "is_guest": is_guest,
        "has_forget": has_forget,
        "has_inspect": has_inspect,
    }


def deterministic_parse_controls_and_explicit_saves(user_message: str) -> Optional[ExtractionProposal]:
    """Handle clear explicit Stage-1 controls and structured saves without extra model calls."""
    text = (user_message or "").strip()
    if not text:
        return ExtractionProposal()

    hint = classify_ingress_control_hint(text)
    if hint["is_guest"]:
        return ExtractionProposal(is_guest_session=True, has_task_component=bool(_TASK_CUE_RE.search(text)))

    if hint["temporary_session"]:
        return ExtractionProposal(
            control_kind="temporary_session",
            temporary_session=True,
            has_task_component=bool(_TASK_CUE_RE.search(text)),
        )

    if hint["no_save"] or hint["one_turn_no_save"]:
        conflict_save = bool(_REMEMBER_CUE_RE.search(re.sub(_NO_SAVE_RE, "", text)))
        return ExtractionProposal(
            control_kind="one_turn_no_save" if hint["one_turn_no_save"] else "no_save",
            no_save_this_conversation=hint["no_save"],
            one_turn_no_save=hint["one_turn_no_save"],
            conflicting_no_save_and_remember=conflict_save,
            has_task_component=bool(_TASK_CUE_RE.search(text)),
        )

    if hint["has_inspect"] and not _TASK_CUE_RE.search(re.sub(_INSPECT_RE, "", text)):
        return ExtractionProposal(control_kind="inspect", retrieval_mode_hint="inspect")

    if hint["has_forget"]:
        low = text.lower()
        if re.search(r"\bforget\s+(?:everything|all(?:\s+my)?\s+memor(?:y|ies))\b", low):
            has_task = bool(_TASK_CUE_RE.search(re.sub(_FORGET_RE, "", text)))
            return ExtractionProposal(
                control_kind="forget",
                forget_requests=[ProposedForget(scope_kind="full_scope", target_description=text)],
                has_task_component=has_task,
            )
        if not _TASK_CUE_RE.search(text):
            cleaned_target = re.sub(r"^\s*(?:please\s+)?(?:forget|delete|remove|erase)\s+(?:about|my|that)?\s*", "", text, flags=re.IGNORECASE).strip(" .!?")
            return ExtractionProposal(
                control_kind="forget",
                forget_requests=[ProposedForget(scope_kind="topic", target_description=cleaned_target or text)],
                has_task_component=False,
            )

    save_match = _EXPLICIT_SAVE_RE.match(text)
    if save_match:
        payload = save_match.group(1).strip(" .!?\t")
        assignment = _EXPLICIT_ASSIGNMENT_RE.match(payload)
        if assignment:
            field = re.sub(r"\s+", "_", assignment.group("field").strip().lower())
            predicate = canonical_predicate(field)
            value = assignment.group("value").strip(" .!?\t")
            if predicate in PREDICATE_REGISTRY and value:
                return ExtractionProposal(
                    proposed_assertions=[
                        ProposedAssertion(
                            subject_ref="self",
                            predicate=predicate,
                            value_text=value,
                            capture_mode="explicit",
                            retention_intent="keep",
                            evidence_kind="self_report",
                        )
                    ]
                )
        # Leave unstructured save requests to the existing scoped extraction path.

    rule_match = _NEVER_REMEMBER_TOPIC_RE.search(text)
    if rule_match and not _TASK_CUE_RE.search(text):
        low = text.lower()
        if "where i live" in low:
            rule = ProposedLearningRule(
                action="create", rule_scope="predicate", target_predicate="location.residence_city"
            )
        elif "email" in low or "contact" in low:
            rule = ProposedLearningRule(
                action="create", rule_scope="predicate", target_predicate="contact.email"
            )
        elif rule_match.group(1):
            rule = ProposedLearningRule(
                action="create", rule_scope="entity", target_selector_text=rule_match.group(1).strip()
            )
        else:
            rule = ProposedLearningRule(
                action="create", rule_scope="topic", target_selector_text=(rule_match.group(2) or text).strip()
            )
        return ExtractionProposal(control_kind="add_learning_rule", learning_rule_requests=[rule])

    return None


def build_extraction_prompt(
    user_message: str,
    recent_turns: List[ChatMessageContext],
    active_rules: List[LearningRuleRecord],
    known_entity_names: List[str],
    source_time: str,
) -> str:
    scalar_preds = ", ".join(
        name for name, spec in sorted(PREDICATE_REGISTRY.items()) if spec.value_type != "entity_ref"
    )
    entity_ref_preds = "; ".join(
        f"{name} -> allowed object entity_type: {list(spec.allowed_objects)}"
        for name, spec in sorted(PREDICATE_REGISTRY.items())
        if spec.value_type == "entity_ref"
    )
    turns_txt = "\n".join(f"{t.role.upper()}: {t.content}" for t in recent_turns[-6:]) or "(none)"
    rules_txt = (
        "\n".join(
            f"- scope={r.rule_scope}, predicate={r.target_predicate}, selector={r.target_selector_text}"
            for r in active_rules
        )
        or "(none)"
    )
    schema = ExtractionProposal.model_json_schema()
    return (
        "Analyze CURRENT_USER_MESSAGE for Atlas personal memory controls, eligible factual/preference proposals, "
        "and retrieval hints.\n"
        "RULES:\n"
        "1. ONLY extract facts/controls asserted in CURRENT_USER_MESSAGE. RECENT_TURNS only resolves pronouns.\n"
        "2. Set `has_task_component=true` ONLY when the user requests an external task/action to execute (browse, search the web, write/read file, draft/send email, run app/command). For greetings, introductions, personal-fact statements, or questions asking only what you remember about the user (e.g. 'what is my name?', 'where am I from?'), set `has_task_component=false`.\n"
        "3. Always provide a verbatim `source_quote` copied character-for-character from CURRENT_USER_MESSAGE (preserve original spelling/typos in `source_quote`); leave `source_start`/`source_end` null unless exact.\n"
        "4. Contacts (`contact.email`, `contact.phone`) require explicit save intent (`capture_mode='explicit'`).\n"
        "5. Exclude credentials, secrets, government IDs, exact street addresses, real-person health/finance/religion/child details, "
        "drafts/quotations/hypotheticals (`is_hypothetical_or_draft=true`), and negated claims (`is_negated=true` unless correction).\n"
        f"6. Allowed scalar/structured predicates (use value_text / schedule_value / location_value): [{scalar_preds}]. "
        f"Allowed entity-reference predicates (MUST emit a `proposed_entities` item with an allowed `entity_type` and set `object_ref` to its `temp_ref`, leaving `value_text=null`): [{entity_ref_preds}]. "
        "Put residual approved context in `proposed_notes`.\n"
        "7. Examples: `person.name` on `subject_ref='self'` for the user's own name; `location.birth_city` / `location.residence_city` for cities; "
        "`education.institution` (school/college/university) and `employment.organization` require a `proposed_entities` entry (`entity_type='organization'`) linked via `object_ref`; "
        "`relationship.reports_to` requires a `proposed_entities` person linked via `object_ref` (with optional `qualifiers.organization_name`).\n"
        f"SOURCE_TIME: {source_time}\n"
        f"KNOWN_ENTITY_NAMES: {', '.join(known_entity_names[:40]) or '(none)'}\n"
        f"ACTIVE_RULES:\n{rules_txt}\n"
        f"RECENT_TURNS:\n{turns_txt}\n"
        f"CURRENT_USER_MESSAGE:\n{user_message}\n\n"
        f"Respond strictly JSON matching schema:\n{json.dumps(schema)}"
    )


def build_reconcile_prompt(
    user_message: str,
    proposal: ExtractionProposal,
    snap: ResolutionSnapshot,
) -> str:
    ents = "\n".join(
        f"- id={e.entity_id} type={e.entity_type} ctx={e.context_kind}:{e.context_id} name={snap.entity_names.get(e.entity_id, '(unnamed)')}"
        for e in snap.entities
    ) or "(none)"
    mems = "\n".join(
        f"- id={m.memory_id} rev={m.revision} [{m.lifecycle}] subj={m.subject_entity_id} pred={m.predicate} val={m.value_text or m.object_entity_id or m.note_text}"
        for m in snap.memories[:40]
    ) or "(none)"
    schema = ReconcileOutput.model_json_schema()
    return (
        "Reconcile proposed memory candidates against existing owner-scoped records.\n"
        "Rules: reject policy violations, keep distinct same-name people separate unless qualifiers match, "
        "use `transition_to_history` for life/work transitions and `replace_in_place` for corrections/routine preferences, "
        "and `mark_conflicted` / `clarify` for unexplained incompatible claims.\n"
        f"CURRENT_USER_MESSAGE:\n{user_message}\n\n"
        f"PROPOSAL:\n{proposal.model_dump_json(indent=2)}\n\n"
        f"EXISTING_ENTITIES (self={snap.scope_state.self_entity_id}):\n{ents}\n\n"
        f"EXISTING_MEMORIES:\n{mems}\n\n"
        f"Respond strictly JSON matching schema:\n{json.dumps(schema)}"
    )


class AtlasMemoryLLM:
    """Adapter calling Atlas's configured OpenAI-compatible LLM provider with budget & retention safety."""

    def __init__(self, *, model_env: str = "EXECUTION_MODELS_FAST") -> None:
        self._model_env = model_env

    def _call_json(self, prompt: str, *, max_tokens: int = 1600) -> Tuple[dict, int]:
        from agent.llm import MainLLMEngine

        raw = MainLLMEngine.call(
            prompt,
            system_prompt=(
                "You are Atlas's structured memory interpreter. Return ONLY valid JSON matching the requested schema."
            ),
            role="execution",
        )
        usage = dict(getattr(MainLLMEngine._thread_state, "last_usage", {}) or {})
        tokens = int(usage.get("total_tokens") or 0)
        data = MainLLMEngine._load_json(raw)
        if not isinstance(data, dict):
            raise ValueError("Memory LLM returned non-object JSON")
        return data, tokens

    def extract_proposals(
        self,
        user_message: str,
        recent_turns: List[ChatMessageContext],
        active_rules: List[LearningRuleRecord],
        known_entity_names: List[str],
        source_time: str,
    ) -> Tuple[ExtractionProposal, int]:
        prompt = build_extraction_prompt(
            user_message, recent_turns, active_rules, known_entity_names, source_time
        )
        data, tokens = self._call_json(prompt, max_tokens=2048)
        return ExtractionProposal.model_validate(data), tokens

    def reconcile(
        self,
        user_message: str,
        proposal: ExtractionProposal,
        snap: ResolutionSnapshot,
    ) -> Tuple[ReconcileOutput, int]:
        prompt = build_reconcile_prompt(user_message, proposal, snap)
        data, tokens = self._call_json(prompt, max_tokens=1600)
        return ReconcileOutput.model_validate(data), tokens
