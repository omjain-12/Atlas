"""Declarative predicate registry, slot keys, and canonical qualifier normalization."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Dict, Literal, Optional, Tuple

from .models import (
    CaptureMode,
    ContextKind,
    EntityType,
    MemoryRecord,
    Qualifiers,
    UseScope,
    ValueType,
)

REGISTRY_VERSION = 1
POLICY_VERSION = 1

UpdateRule = Literal[
    "replace_correction",
    "purge_on_correction",
    "keep_transition_history",
    "replace_obsolete",
    "keep_milestone",
]


@dataclass(frozen=True)
class PredicateSpec:
    name: str
    family: str
    allowed_subjects: Tuple[EntityType, ...]
    allowed_contexts: Tuple[ContextKind, ...]
    value_type: ValueType
    is_single_valued: bool
    use_scope: UseScope
    index_policy: Literal["normal", "restricted_exact"]
    update_rule: UpdateRule
    allowed_objects: Tuple[EntityType, ...] = ()
    enum_values: Tuple[str, ...] = ()
    allowed_qualifiers: Tuple[str, ...] = ()
    requires_explicit_capture: bool = False
    keeps_auto_history: bool = False


ALL_ENTITY_TYPES: Tuple[EntityType, ...] = (
    "self",
    "person",
    "organization",
    "business",
    "project",
    "activity",
    "event",
    "character",
    "place",
    "other",
)
ALL_CONTEXTS: Tuple[ContextKind, ...] = (
    "real_world",
    "fictional_project",
    "general_reference",
)

PREDICATE_ALIASES: Dict[str, str] = {
    "name": "person.name",
    "alias": "person.alias",
    "preferred_language": "preference.language",
    "units": "preference.units",
    "answer_length": "preference.response_style",
    "response_style": "preference.response_style",
    "draft_tone": "preference.draft_tone",
    "answer_format": "preference.format",
    "explanation_level": "preference.explanation_level",
    "diet": "preference.diet",
    "food_preference": "preference.food",
    "works_at": "employment.organization",
    "occupation": "employment.role",
    "employment_state": "employment.state",
    "residence_city": "location.residence_city",
    "birth_city": "location.birth_city",
    "reports_to": "relationship.reports_to",
    "colleague_of": "relationship.colleague_of",
    "related_to": "relationship.related_to",
    "works_on": "relationship.works_on",
    "operates": "relationship.operates",
    "pursues": "relationship.pursues",
    "status": "project.status",
    "deadline": "project.deadline",
    "activity_kind": "activity.kind",
    "target_role": "activity.target_role",
    "occurs_on": "event.occurs_on",
    "business_hours": "business.hours",
    "location": "business.location",
    "character_in": "fiction.character_in",
    "school": "education.institution",
    "college": "education.institution",
    "university": "education.institution",
    "alma_mater": "education.institution",
    "degree": "education.degree",
    "major": "education.degree",
    "skill": "skill.technical",
    "technical_skill": "skill.technical",
    "hobby": "hobby.interest",
    "interest": "hobby.interest",
}

PREDICATE_REGISTRY: Dict[str, PredicateSpec] = {
    # Identity
    "person.name": PredicateSpec(
        name="person.name",
        family="identity",
        allowed_subjects=ALL_ENTITY_TYPES,
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
    ),
    "person.alias": PredicateSpec(
        name="person.alias",
        family="identity",
        allowed_subjects=ALL_ENTITY_TYPES,
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
    ),
    "location.birth_city": PredicateSpec(
        name="location.birth_city",
        family="identity",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="purge_on_correction",
    ),
    "location.residence_city": PredicateSpec(
        name="location.residence_city",
        family="identity",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        keeps_auto_history=True,
    ),
    # Work
    "employment.organization": PredicateSpec(
        name="employment.organization",
        family="work",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("organization", "business", "other"),
        keeps_auto_history=True,
    ),
    "employment.role": PredicateSpec(
        name="employment.role",
        family="work",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        keeps_auto_history=True,
    ),
    "employment.state": PredicateSpec(
        name="employment.state",
        family="work",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="enum",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        enum_values=(
            "employed",
            "self_employed",
            "retired",
            "student",
            "job_seeking",
            "unspecified",
        ),
        keeps_auto_history=True,
    ),
    # Preferences
    "preference.language": PredicateSpec(
        name="preference.language",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="text",
        is_single_valued=True,
        use_scope="response_default",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "preference.units": PredicateSpec(
        name="preference.units",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="enum",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
        enum_values=(
            "miles",
            "kilometres",
            "metric",
            "imperial",
            "celsius",
            "fahrenheit",
            "kg",
            "lb",
        ),
    ),
    "preference.response_style": PredicateSpec(
        name="preference.response_style",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="text",
        is_single_valued=True,
        use_scope="response_default",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "preference.draft_tone": PredicateSpec(
        name="preference.draft_tone",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="text",
        is_single_valued=True,
        use_scope="response_default",
        index_policy="normal",
        update_rule="replace_obsolete",
        allowed_qualifiers=("domain_scope", "channel", "recipient_id", "recipient_role"),
    ),
    "preference.format": PredicateSpec(
        name="preference.format",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="enum",
        is_single_valued=True,
        use_scope="response_default",
        index_policy="normal",
        update_rule="replace_obsolete",
        enum_values=("bullet_options", "table", "prose", "concise_steps"),
        allowed_qualifiers=("domain_scope", "channel", "recipient_id", "recipient_role"),
    ),
    "preference.explanation_level": PredicateSpec(
        name="preference.explanation_level",
        family="preferences",
        allowed_subjects=("self",),
        allowed_contexts=("real_world",),
        value_type="enum",
        is_single_valued=True,
        use_scope="response_default",
        index_policy="normal",
        update_rule="replace_obsolete",
        enum_values=("simple", "normal", "technical"),
        allowed_qualifiers=("domain_scope",),
    ),
    "preference.diet": PredicateSpec(
        name="preference.diet",
        family="preferences",
        allowed_subjects=("self", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
        allowed_qualifiers=("domain_scope",),
    ),
    "preference.food": PredicateSpec(
        name="preference.food",
        family="preferences",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
        allowed_qualifiers=("domain_scope", "like_or_avoid"),
    ),
    # Relationships
    "relationship.reports_to": PredicateSpec(
        name="relationship.reports_to",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("self", "person", "character"),
        allowed_qualifiers=("organization_id", "organization_name", "project_id"),
        keeps_auto_history=True,
    ),
    "relationship.colleague_of": PredicateSpec(
        name="relationship.colleague_of",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("self", "person", "character"),
        allowed_qualifiers=("organization_id", "organization_name", "project_id", "relation_role"),
        keeps_auto_history=True,
    ),
    "relationship.related_to": PredicateSpec(
        name="relationship.related_to",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("self", "person", "character"),
        allowed_qualifiers=("relation_role", "relative_age"),
        keeps_auto_history=True,
    ),
    "relationship.works_on": PredicateSpec(
        name="relationship.works_on",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=("real_world", "general_reference"),
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("project", "activity", "other"),
        allowed_qualifiers=("organization_id", "organization_name", "project_id", "relation_role"),
        keeps_auto_history=True,
    ),
    "relationship.operates": PredicateSpec(
        name="relationship.operates",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("business", "organization", "project", "other"),
        allowed_qualifiers=("organization_id", "organization_name", "project_id"),
        keeps_auto_history=True,
    ),
    "relationship.pursues": PredicateSpec(
        name="relationship.pursues",
        family="relationships",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
        allowed_objects=("activity", "project", "event", "other"),
        allowed_qualifiers=("domain_scope",),
    ),
    # Education, Skills, and Hobbies
    "education.institution": PredicateSpec(
        name="education.institution",
        family="education",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=("real_world", "fictional_project"),
        value_type="entity_ref",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        allowed_objects=("organization", "business", "other"),
        allowed_qualifiers=("education_episode_id", "domain_scope"),
        keeps_auto_history=True,
    ),
    "education.degree": PredicateSpec(
        name="education.degree",
        family="education",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=("real_world", "fictional_project"),
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
        allowed_qualifiers=("education_episode_id", "organization_id", "organization_name", "domain_scope"),
    ),
    "skill.technical": PredicateSpec(
        name="skill.technical",
        family="profile",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=("real_world", "fictional_project"),
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
        allowed_qualifiers=("domain_scope", "project_id", "organization_id", "organization_name"),
    ),
    "hobby.interest": PredicateSpec(
        name="hobby.interest",
        family="profile",
        allowed_subjects=("self", "person", "character"),
        allowed_contexts=("real_world", "fictional_project"),
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
        allowed_qualifiers=("domain_scope", "like_or_avoid"),
    ),
    # Contacts
    "contact.email": PredicateSpec(
        name="contact.email",
        family="contacts",
        allowed_subjects=("self", "person", "business", "organization"),
        allowed_contexts=("real_world",),
        value_type="contact_text",
        is_single_valued=True,
        use_scope="on_request",
        index_policy="restricted_exact",
        update_rule="replace_obsolete",
        allowed_qualifiers=("contact_label", "organization_id", "organization_name"),
        requires_explicit_capture=True,
    ),
    "contact.phone": PredicateSpec(
        name="contact.phone",
        family="contacts",
        allowed_subjects=("self", "person", "business", "organization"),
        allowed_contexts=("real_world",),
        value_type="contact_text",
        is_single_valued=True,
        use_scope="on_request",
        index_policy="restricted_exact",
        update_rule="replace_obsolete",
        allowed_qualifiers=("contact_label", "organization_id", "organization_name"),
        requires_explicit_capture=True,
    ),
    # Context / Projects / Activities / Events / Business
    "project.fact": PredicateSpec(
        name="project.fact",
        family="context",
        allowed_subjects=("project", "activity", "organization", "self"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
        requires_explicit_capture=True,
    ),
    "project.status": PredicateSpec(
        name="project.status",
        family="context",
        allowed_subjects=("activity", "event", "project"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="enum",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_milestone",
        enum_values=("planned", "active", "completed", "paused", "cancelled"),
    ),
    "project.deadline": PredicateSpec(
        name="project.deadline",
        family="context",
        allowed_subjects=("activity", "event", "project"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="date_text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "activity.kind": PredicateSpec(
        name="activity.kind",
        family="context",
        allowed_subjects=("activity", "event", "project"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
    ),
    "activity.target_role": PredicateSpec(
        name="activity.target_role",
        family="context",
        allowed_subjects=("activity", "project"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "event.occurs_on": PredicateSpec(
        name="event.occurs_on",
        family="context",
        allowed_subjects=("event", "activity"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="date_text",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "business.hours": PredicateSpec(
        name="business.hours",
        family="business",
        allowed_subjects=("business", "organization"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="schedule_json",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_obsolete",
    ),
    "business.location": PredicateSpec(
        name="business.location",
        family="business",
        allowed_subjects=("business", "event", "organization", "place"),
        allowed_contexts=ALL_CONTEXTS,
        value_type="location_json",
        is_single_valued=True,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="keep_transition_history",
        keeps_auto_history=True,
    ),
    # Fiction-only
    "fiction.character_in": PredicateSpec(
        name="fiction.character_in",
        family="fiction",
        allowed_subjects=("character",),
        allowed_contexts=("fictional_project",),
        value_type="entity_ref",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
        allowed_objects=("project", "other"),
    ),
    "fiction.condition": PredicateSpec(
        name="fiction.condition",
        family="fiction",
        allowed_subjects=("character",),
        allowed_contexts=("fictional_project",),
        value_type="text",
        is_single_valued=False,
        use_scope="topic_bound",
        index_policy="normal",
        update_rule="replace_correction",
    ),
}


def canonical_predicate(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    cleaned = name.strip()
    return PREDICATE_ALIASES.get(cleaned, cleaned)


def norm_scope(predicate: str, qualifiers: Qualifiers) -> str:
    parts = []
    if predicate != "education.institution":
        if qualifiers.organization_id:
            parts.append(f"org={qualifiers.organization_id.strip()}")
        elif qualifiers.organization_name:
            parts.append(f"org_name={qualifiers.organization_name.strip().lower()}")
    if predicate in {"education.institution", "education.degree"} and qualifiers.education_episode_id:
        parts.append(f"edu={qualifiers.education_episode_id.strip().lower()}")
    if qualifiers.project_id:
        parts.append(f"project={qualifiers.project_id.strip()}")
    if qualifiers.channel:
        parts.append(f"channel={qualifiers.channel.strip().lower()}")
    if qualifiers.recipient_id:
        parts.append(f"recipient={qualifiers.recipient_id.strip()}")
    elif qualifiers.recipient_role:
        parts.append(f"recipient_role={qualifiers.recipient_role.strip().lower()}")
    if qualifiers.domain_scope:
        parts.append(f"domain={qualifiers.domain_scope.strip().lower()}")
    if predicate in {"contact.email", "contact.phone"} and qualifiers.contact_label:
        parts.append(f"label={qualifiers.contact_label.strip().lower()}")
    if predicate == "fiction.condition" and qualifiers.edit_scope:
        parts.append(f"edit={qualifiers.edit_scope.strip().lower()}")
    if predicate in {"relationship.related_to", "relationship.colleague_of"} and qualifiers.relation_role:
        parts.append(f"role={qualifiers.relation_role.strip().lower()}")
    return ";".join(parts) if parts else "default"


def normalize_literal_member_key(value_text: Optional[str]) -> str:
    """Conservative literal member key that preserves distinct technical terms and variants."""
    return " ".join((value_text or "").strip().casefold().split())


def qualifiers_to_json(qualifiers: Qualifiers) -> str:
    data = qualifiers.model_dump(exclude_none=True)
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def compute_slot_key(
    context_id: str,
    subject_entity_id: str,
    predicate: Optional[str],
    qualifiers: Qualifiers,
    object_entity_id: Optional[str] = None,
    value_text: Optional[str] = None,
    memory_id: Optional[str] = None,
) -> Tuple[str, bool]:
    if predicate is None:
        if not memory_id:
            raise ValueError("memory_id is required to compute a note slot_key")
        return f"{context_id}|{subject_entity_id}|note|{memory_id}", False

    canon = canonical_predicate(predicate)
    spec = PREDICATE_REGISTRY.get(canon or "")
    if spec is None:
        raise ValueError(f"Unknown predicate: {predicate}")

    scope = norm_scope(spec.name, qualifiers)
    if spec.is_single_valued:
        return f"{context_id}|{subject_entity_id}|{spec.name}|{scope}", True

    if spec.value_type == "entity_ref":
        member_key = (object_entity_id or "").strip()
    else:
        member_key = normalize_literal_member_key(value_text)
    return f"{context_id}|{subject_entity_id}|{spec.name}|{scope}|{member_key}", False


def effective_capture_mode(predicate: Optional[str], proposed: CaptureMode) -> CaptureMode:
    canon = canonical_predicate(predicate)
    if canon and canon in PREDICATE_REGISTRY and PREDICATE_REGISTRY[canon].requires_explicit_capture:
        return "explicit"
    return proposed


def memory_uses_normal_index(memory: MemoryRecord) -> bool:
    return (
        memory.index_policy == "normal"
        and memory.predicate not in {"contact.email", "contact.phone"}
        and memory.lifecycle in {"current", "historical"}
    )
