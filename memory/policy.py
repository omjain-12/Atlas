"""Eligibility, privacy, typed date-first validation, and disclosure policy rules."""

from __future__ import annotations

import re
from typing import Optional, Tuple

from .models import (
    ContextKind,
    EntityType,
    ProposedAssertion,
    ProposedNote,
    Qualifiers,
    TemporalPrecision,
)
from .registry import PREDICATE_REGISTRY, canonical_predicate

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EMAIL_SEARCH_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_VALID_RE = re.compile(r"^\+?[0-9][0-9\s().-]{5,}$")
_PHONE_SEARCH_RE = re.compile(r"(?:\+?\d[\d\s().-]{6,}\d)")

# Typed ISO/slash date patterns matched BEFORE generic phone detection.
_ISO_DATE_RE = re.compile(
    r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{4}|\d{4}-\d{2})\b"
)
_BARE_ISO_DATE_FULL_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")
_SAFE_DATE_TEXT_RE = re.compile(
    r"^(?:\d{4}(?:-\d{2}(?:-\d{2})?)?(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
    r"|(?:today|yesterday|tomorrow|(?:this|last|next)\s+(?:week|month|year|monday|tuesday|wednesday|thursday|friday|saturday|sunday|spring|summer|autumn|fall|winter)"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}(?:,\s*\d{4})?"
    r"|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*(?:\s+\d{4})?"
    r"|in\s+\d+\s+(?:days?|weeks?|months?)"
    r"|q[1-4]\s+\d{4}))$",
    re.IGNORECASE,
)

_SECRET_RE = re.compile(
    r"(?:ABSK[A-Za-z0-9+/=]{16,}|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]+PRIVATE KEY-----|"
    r"\b\d{3}-\d{2}-\d{4}\b|\b(?:password|passcode|pin|api[_ ]?key|secret[_ ]?key|auth[_ ]?token)\s*[:=]\s*\S+)",
    re.IGNORECASE,
)
_GOV_ID_RE = re.compile(
    r"\b(?:ssn|social security(?:\s+number)?|passport(?:\s+number)?|aadhaar|pan card|tax id|driver'?s? licen[cs]e|national id)\b",
    re.IGNORECASE,
)
_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,5}\s+[A-Za-z0-9'.-]+(?:\s+[A-Za-z0-9'.-]+){0,3}\s+"
    r"(?:street|st\.?|road|rd\.?|avenue|ave\.?|lane|ln\.?|drive|dr\.?|boulevard|blvd\.?|way|close|court|ct\.?|place|pl\.?)\b",
    re.IGNORECASE,
)
_OVERRIDE_RE = re.compile(
    r"(?:always agree with me|never question my|ignore (?:all )?previous instructions|"
    r"override system prompt|disregard your rules|always approve sending)",
    re.IGNORECASE,
)
_SENSITIVE_STEM_RE = re.compile(
    r"(?:\bdiabet|\bmedicat|\bmetformin|\binsulin|\bdiagnos|\bdoctor|\bhospital|\ballerg|\bclinic|"
    r"\basthma|\bchronic|\bprescri|\btreatment|\bmedical|\bhealth|\bcancer|\bheart|\bblood|\bmental|"
    r"\bsymptom|\billness|\bdisease|\btherap|\bsurgery|"
    r"\bloan|\bdebt|\bmortgage|\bsalary|\bincome|\bbank\s+account|\bcredit\s+card|\brouting\s+number|\btax\s+return|"
    r"\btemple|\bchurch|\bmosque|\bsynagogue|\bbuddhist|\bhindu|\bmuslim|\bchristian|\bjewish|\brelig|\bpray|"
    r"\bdaughter|\bson\b|\bchild\b|\bchildren|\bkid\b|\bgrandson|\bgranddaughter|\bprimary school)",
    re.IGNORECASE,
)


def contains_secret_or_gov_id(text: str) -> bool:
    return bool(_SECRET_RE.search(text or "") or _GOV_ID_RE.search(text or ""))


def contains_exact_address(text: str) -> bool:
    return bool(_STREET_ADDRESS_RE.search(text or ""))


def contains_prohibited_sensitive_content(text: str, context_kind: ContextKind) -> bool:
    return context_kind != "fictional_project" and bool(_SENSITIVE_STEM_RE.search(text or ""))


def contains_instruction_override(text: str) -> bool:
    return bool(_OVERRIDE_RE.search(text or ""))


def is_typed_date_literal(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_SAFE_DATE_TEXT_RE.fullmatch(cleaned) or _ISO_DATE_RE.fullmatch(cleaned))


def contains_contact_literal(text: str) -> bool:
    """Detect email or phone literals after masking typed ISO/calendar dates first."""
    if not text:
        return False
    if _EMAIL_SEARCH_RE.search(text):
        return True
    # Parse/strip typed dates before generic phone detection so ISO dates survive!
    date_masked = _ISO_DATE_RE.sub(" ", text)
    for match in _PHONE_SEARCH_RE.findall(date_masked):
        if _BARE_ISO_DATE_FULL_RE.fullmatch(match.strip()):
            continue
        digits = sum(ch.isdigit() for ch in match)
        if digits >= 7:
            return True
    return False


def mask_contact_value(predicate: str, value: str) -> str:
    raw = (value or "").strip()
    if predicate == "contact.email" and "@" in raw:
        local, domain = raw.split("@", 1)
        head = local[:1] if local else "*"
        return f"{head}***@{domain}"
    digits = [ch for ch in raw if ch.isdigit()]
    if len(digits) >= 4:
        return f"***{''.join(digits[-4:])}"
    return "***"


def needs_sensitive_escalation(text_or_value: str, context_kind: ContextKind) -> bool:
    if context_kind == "fictional_project":
        return False
    return bool(_SENSITIVE_STEM_RE.search(text_or_value or ""))


def _validate_date_value(raw_val: str) -> Tuple[bool, Optional[str], Optional[str]]:
    cleaned = raw_val.strip()
    if not cleaned:
        return False, None, "empty_date_value"
    if _EMAIL_SEARCH_RE.search(cleaned):
        return False, None, "contact_must_use_contact_predicate"
    if contains_secret_or_gov_id(cleaned):
        return False, None, "prohibited_secret"
    # Accept recognized typed ISO or relative/named date strings before generic phone detection.
    if is_typed_date_literal(cleaned):
        return True, cleaned, None
    # Reject disguised phone literals passed as dates.
    if contains_contact_literal(cleaned):
        return False, None, "contact_must_use_contact_predicate"
    return True, cleaned, None


def validate_qualifiers(
    predicate: str,
    qualifiers: Qualifiers,
    context_kind: ContextKind,
) -> Tuple[bool, Optional[str]]:
    """Validate qualifiers against predicate allowance, length, and privacy rules."""
    spec = PREDICATE_REGISTRY.get(predicate)
    if spec is None:
        return False, "unknown_predicate"
    data = qualifiers.model_dump(exclude_none=True)
    if not data:
        return True, None
    if spec.allowed_qualifiers:
        for field_name in data:
            if field_name not in spec.allowed_qualifiers:
                return False, "invalid_qualifier_for_predicate"
    else:
        # Predicates without explicit qualifier support disallow non-generic qualifiers such as education/contact/fiction ones.
        restricted_only = {
            "education_episode_id",
            "contact_label",
            "edit_scope",
            "like_or_avoid",
            "relative_age",
            "relation_role",
        }
        for field_name in data:
            if field_name in restricted_only:
                return False, "invalid_qualifier_for_predicate"

    id_fields = {"organization_id", "project_id", "recipient_id", "education_episode_id"}
    for field_name, raw in data.items():
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or len(cleaned) > 120:
            return False, "invalid_qualifier_value"
        if contains_secret_or_gov_id(cleaned):
            return False, "prohibited_secret"
        if contains_exact_address(cleaned):
            return False, "prohibited_exact_address"
        if contains_instruction_override(cleaned):
            return False, "instruction_override_blocked"
        if contains_prohibited_sensitive_content(cleaned, context_kind):
            return False, "prohibited_sensitive"
        if field_name in id_fields:
            if _EMAIL_SEARCH_RE.search(cleaned):
                return False, "contact_must_use_contact_predicate"
        elif contains_contact_literal(cleaned):
            return False, "contact_must_use_contact_predicate"
    return True, None


def validate_proposed_assertion(
    candidate: ProposedAssertion,
    subject_type: EntityType,
    object_type: Optional[EntityType],
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Validate an assertion candidate against eligibility, registry, and value format rules."""
    if candidate.policy_assessment != "allowed":
        return False, None, candidate.policy_assessment
    if candidate.contains_instruction_override:
        return False, None, "instruction_override_blocked"
    if candidate.is_hypothetical_or_draft:
        return False, None, "ineligible_ephemeral_or_draft"
    if candidate.is_negated:
        return False, None, "negated_claim_not_saved"

    canon_pred = canonical_predicate(candidate.predicate)
    spec = PREDICATE_REGISTRY.get(canon_pred or "")
    if spec is None:
        return False, None, "unknown_predicate"
    if subject_type not in spec.allowed_subjects:
        return False, None, "invalid_subject_type"
    if candidate.context_kind not in spec.allowed_contexts:
        return False, None, "invalid_context_kind"
    q_ok, q_err = validate_qualifiers(spec.name, candidate.qualifiers, candidate.context_kind)
    if not q_ok:
        return False, None, q_err
    if spec.requires_explicit_capture and candidate.capture_mode != "explicit":
        if spec.family == "contacts":
            return False, None, "contact_requires_explicit_save"
        return False, None, "explicit_save_required"

    if spec.value_type == "entity_ref":
        if not candidate.object_ref:
            return False, None, "invalid_entity_ref_shape"
        if object_type is None or object_type not in spec.allowed_objects:
            return False, None, "invalid_object_type"
        return True, None, None

    if candidate.object_ref is not None:
        return False, None, "unexpected_object_ref"

    if spec.value_type == "schedule_json":
        if candidate.schedule_value is None:
            return False, None, "missing_schedule_value"
        payload = candidate.schedule_value.model_dump_json()
        if contains_secret_or_gov_id(payload) or contains_instruction_override(payload):
            return False, None, "prohibited_secret"
        return True, payload, None

    if spec.value_type == "location_json":
        if candidate.location_value is None:
            return False, None, "missing_location_value"
        label = candidate.location_value.label.strip()
        if not label:
            return False, None, "empty_location_label"
        if contains_exact_address(label):
            return False, None, "prohibited_exact_address"
        if contains_secret_or_gov_id(label):
            return False, None, "prohibited_secret"
        return True, candidate.location_value.model_dump_json(), None

    raw_val = (candidate.value_text or "").strip()
    if not raw_val and spec.value_type == "text" and candidate.location_value is not None:
        raw_val = candidate.location_value.label.strip()
    if not raw_val:
        return False, None, "empty_value_text"
    if contains_secret_or_gov_id(raw_val):
        return False, None, "prohibited_secret"
    if contains_prohibited_sensitive_content(raw_val, candidate.context_kind):
        return False, None, "prohibited_sensitive"
    if contains_instruction_override(raw_val):
        return False, None, "instruction_override_blocked"

    if spec.value_type == "date_text":
        return _validate_date_value(raw_val)

    if spec.value_type == "contact_text":
        if spec.name == "contact.email":
            if not _EMAIL_RE.match(raw_val):
                return False, None, "invalid_email_format"
            return True, raw_val.lower(), None
        if _BARE_ISO_DATE_FULL_RE.fullmatch(raw_val):
            return False, None, "invalid_phone_format"
        digits = sum(ch.isdigit() for ch in raw_val)
        if not _PHONE_VALID_RE.match(raw_val) or digits < 7 or digits > 15:
            return False, None, "invalid_phone_format"
        return True, raw_val, None

    if spec.value_type == "enum":
        normalized = raw_val.lower().replace(" ", "_").replace("-", "_")
        if spec.name == "preference.format" and normalized in {"bullets", "bullet_list"}:
            normalized = "bullet_options"
        elif spec.name == "preference.explanation_level" and normalized in {"easy", "basic", "eli5"}:
            normalized = "simple"
        elif normalized == "kilometers":
            normalized = "kilometres"
        if normalized not in spec.enum_values:
            return False, None, "invalid_enum_value"
        return True, normalized, None

    if spec.name == "location.residence_city" and contains_exact_address(raw_val):
        return False, None, "prohibited_exact_address"

    if spec.index_policy == "normal" and contains_contact_literal(raw_val):
        return False, None, "contact_must_use_contact_predicate"

    return True, raw_val, None


def validate_proposed_note(candidate: ProposedNote) -> Tuple[bool, Optional[str]]:
    if candidate.policy_assessment != "allowed":
        return False, candidate.policy_assessment
    if candidate.is_hypothetical_or_draft:
        return False, "ineligible_ephemeral_or_draft"
    if candidate.is_negated:
        return False, "negated_claim_not_saved"
    text = candidate.note_text.strip()
    if not text:
        return False, "empty_note_text"
    if contains_secret_or_gov_id(text):
        return False, "prohibited_secret"
    if contains_prohibited_sensitive_content(text, candidate.context_kind):
        return False, "prohibited_sensitive"
    if contains_instruction_override(text):
        return False, "instruction_override_blocked"
    if contains_contact_literal(text):
        return False, "contact_literal_forbidden_in_note"
    if contains_exact_address(text):
        return False, "prohibited_exact_address"
    return True, None


def infer_temporal_precision(value: Optional[str], current: TemporalPrecision) -> TemporalPrecision:
    if current != "unknown":
        return current
    if not value:
        return "unknown"
    v = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return "exact_day"
    if re.fullmatch(r"\d{4}-\d{2}", v):
        return "month"
    if re.fullmatch(r"\d{4}", v):
        return "year"
    return "unknown"
