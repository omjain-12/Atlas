"""Generalized collection contracts, record identity tracking, 5-state field coverage, and URL grounding."""

from __future__ import annotations

import hashlib
import re
import time
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import BaseModel, Field


class FieldCoverageState(str, Enum):
    OBSERVED = "observed"
    OBSERVED_EMPTY = "observed_empty"
    NOT_DISPLAYED = "not_displayed"
    NOT_INSPECTED = "not_inspected"
    UNAVAILABLE = "unavailable"


_STATE_RANK: Dict[FieldCoverageState, int] = {
    FieldCoverageState.NOT_INSPECTED: 0,
    FieldCoverageState.NOT_DISPLAYED: 1,
    FieldCoverageState.UNAVAILABLE: 2,
    FieldCoverageState.OBSERVED_EMPTY: 3,
    FieldCoverageState.OBSERVED: 4,
}

_URL_FIELD_NAMES = ("url", "detail_url", "link", "href")
_VOLATILE_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "fbclid",
        "gclid",
        "ref",
        "ref_src",
        "trk",
        "trackingid",
    }
)
_EMPTY_MARKERS = frozenset({"", "n/a", "na", "none", "null", "-", "--", "unknown"})


def normalize_url(url: Optional[str]) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower.startswith(("javascript:", "mailto:", "tel:", "data:", "about:")):
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return ""
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = re.sub(r"/+$", "", parsed.path or "") or "/"
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _VOLATILE_QUERY_PARAMS
    ]
    query = urlencode(sorted(filtered_q))
    return urlunparse((scheme, netloc, path, "", query, ""))


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _EMPTY_MARKERS
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def _normalize_text_token(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def compute_record_identity(
    fields: Dict[str, Any],
    *,
    explicit_identity: Optional[str] = None,
    url: Optional[str] = None,
) -> str:
    if explicit_identity and str(explicit_identity).strip():
        return str(explicit_identity).strip()[:160]
    for id_key in ("identity", "record_identity", "id", "record_id", "external_id"):
        val = fields.get(id_key)
        if val is not None and str(val).strip():
            return f"{id_key}:{str(val).strip()[:120]}"
    norm_url = normalize_url(url)
    if norm_url:
        return f"url:{hashlib.sha1(norm_url.encode('utf-8')).hexdigest()[:16]}"
    parts: List[str] = []
    for k in sorted(fields.keys()):
        if k.startswith("_") or k in _URL_FIELD_NAMES:
            continue
        token = _normalize_text_token(fields.get(k))
        if token and token not in _EMPTY_MARKERS:
            parts.append(f"{k}={token[:80]}")
        if len(parts) >= 4:
            break
    if parts:
        raw_key = "|".join(parts)
        return f"rec:{hashlib.sha1(raw_key.encode('utf-8')).hexdigest()[:16]}"
    return f"rec:{hashlib.sha1(repr(sorted(fields.items())).encode('utf-8')).hexdigest()[:16]}"


class SearchContext(BaseModel):
    url: str = ""
    query: str = ""
    filters: Dict[str, Any] = Field(default_factory=dict)
    mode: str = ""
    view: str = ""
    sort: str = ""
    page: Optional[int] = None
    observed_at: float = Field(default_factory=time.time)

    def context_key(self) -> str:
        norm = normalize_url(self.url) or self.url.strip()
        flt = "|".join(f"{k}={self.filters[k]}" for k in sorted(self.filters.keys()))
        parts = [
            norm,
            self.query.strip().lower(),
            self.mode.strip().lower(),
            self.view.strip().lower(),
            self.sort.strip().lower(),
            flt,
            str(self.page or ""),
        ]
        raw = "::".join(parts)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


class CollectedRecord(BaseModel):
    identity: str
    fields: Dict[str, Any] = Field(default_factory=dict)
    field_states: Dict[str, FieldCoverageState] = Field(default_factory=dict)
    url: Optional[str] = None
    url_grounded: bool = False
    url_source: str = ""
    source_context: Optional[SearchContext] = None
    context_keys: List[str] = Field(default_factory=list)
    first_ordinal: int = 0
    last_ordinal: int = 0
    seen_count: int = 1
    optional_attempts: Dict[str, int] = Field(default_factory=dict)
    observed_at: float = Field(default_factory=time.time)
    notes: List[str] = Field(default_factory=list)

    def is_field_observed(self, field_name: str) -> bool:
        state = self.field_states.get(field_name)
        if state == FieldCoverageState.OBSERVED:
            return not _is_empty_value(self.fields.get(field_name))
        return False

    def missing_required_fields(self, required_fields: Sequence[str]) -> List[str]:
        missing: List[str] = []
        for field_name in required_fields:
            if not self.is_field_observed(field_name):
                missing.append(field_name)
        return missing

    def needs_detail_inspection(self, required_fields: Sequence[str]) -> List[str]:
        inspectable: List[str] = []
        for field_name in required_fields:
            state = self.field_states.get(field_name, FieldCoverageState.NOT_INSPECTED)
            if state in (FieldCoverageState.NOT_DISPLAYED, FieldCoverageState.NOT_INSPECTED):
                inspectable.append(field_name)
        return inspectable


class CollectedRecordSet(BaseModel):
    records: Dict[str, CollectedRecord] = Field(default_factory=dict)
    insertion_order: List[str] = Field(default_factory=list)
    observed_urls: Set[str] = Field(default_factory=set)
    raw_observed_urls: Set[str] = Field(default_factory=set)
    url_sources: Dict[str, str] = Field(default_factory=dict)
    contexts: Dict[str, SearchContext] = Field(default_factory=dict)
    duplicate_url_warnings: List[str] = Field(default_factory=list)
    ungrounded_urls_stripped: int = 0

    def record_url(self, url: Optional[str], *, source: str = "observed_link") -> str:
        raw = str(url or "").strip()
        norm = normalize_url(raw)
        if not norm:
            return ""
        self.observed_urls.add(norm)
        self.raw_observed_urls.add(raw)
        self.url_sources[norm] = source
        return norm

    def record_urls(self, urls: Iterable[Optional[str]], *, source: str = "observed_link") -> int:
        added = 0
        for u in urls:
            norm = self.record_url(u, source=source)
            if norm:
                added += 1
        return added

    def is_url_grounded(self, url: Optional[str]) -> Tuple[bool, str]:
        raw = str(url or "").strip()
        if not raw:
            return False, ""
        norm = normalize_url(raw)
        if not norm:
            return False, ""
        if norm in self.observed_urls or raw in self.raw_observed_urls:
            return True, self.url_sources.get(norm, "observed_link")
        return False, ""

    def _merge_field(
        self,
        record: CollectedRecord,
        field_name: str,
        value: Any,
        incoming_state: Optional[FieldCoverageState] = None,
    ) -> None:
        if incoming_state is None:
            incoming_state = (
                FieldCoverageState.OBSERVED_EMPTY
                if _is_empty_value(value)
                else FieldCoverageState.OBSERVED
            )
        current_state = record.field_states.get(field_name)
        current_rank = _STATE_RANK[current_state] if current_state is not None else -1
        incoming_rank = _STATE_RANK[incoming_state]

        # Preserve already-observed values when virtualized rows rerender without the column.
        if current_state == FieldCoverageState.OBSERVED and incoming_state != FieldCoverageState.OBSERVED:
            return
        if incoming_rank > current_rank:
            record.field_states[field_name] = incoming_state
            if incoming_state == FieldCoverageState.OBSERVED:
                record.fields[field_name] = value
            elif incoming_state == FieldCoverageState.OBSERVED_EMPTY:
                record.fields[field_name] = None
            elif field_name not in record.fields:
                record.fields[field_name] = None
        elif incoming_state == FieldCoverageState.OBSERVED and not _is_empty_value(value):
            record.fields[field_name] = value
            record.field_states[field_name] = FieldCoverageState.OBSERVED

    def upsert_records(
        self,
        raw_records: Sequence[Dict[str, Any]],
        *,
        required_fields: Sequence[str] = (),
        optional_fields: Sequence[str] = (),
        search_context: Optional[SearchContext] = None,
        ground_urls: bool = True,
        ordinal_offset: int = 0,
    ) -> Dict[str, Any]:
        ctx_key = ""
        if search_context is not None:
            ctx_key = search_context.context_key()
            self.contexts[ctx_key] = search_context
            if search_context.url:
                self.record_url(search_context.url, source="navigation")

        inserted = 0
        updated = 0
        stripped_here = 0

        for idx, raw in enumerate(raw_records):
            if not isinstance(raw, dict):
                continue
            explicit_states_raw = raw.get("field_states")
            explicit_states: Dict[str, FieldCoverageState] = {}
            if isinstance(explicit_states_raw, dict):
                for fname, st in explicit_states_raw.items():
                    try:
                        explicit_states[str(fname)] = FieldCoverageState(str(st))
                    except ValueError:
                        pass

            fields_source = raw.get("fields") if isinstance(raw.get("fields"), dict) else raw
            fields_copy: Dict[str, Any] = {
                str(k): v
                for k, v in fields_source.items()
                if k not in ("field_states", "identity", "record_identity", "source_context", "notes")
            }

            raw_url = raw.get("url")
            url_field_key = "url"
            if raw_url is None:
                for cand in _URL_FIELD_NAMES:
                    if fields_copy.get(cand):
                        raw_url = fields_copy.get(cand)
                        url_field_key = cand
                        break

            grounded_url: Optional[str] = None
            url_grounded = False
            url_source = ""
            ungrounded_note = ""
            if raw_url and str(raw_url).strip():
                if ground_urls:
                    ok, src = self.is_url_grounded(str(raw_url))
                    if ok:
                        grounded_url = str(raw_url).strip()
                        url_grounded = True
                        url_source = src
                    else:
                        stripped_here += 1
                        self.ungrounded_urls_stripped += 1
                        for k in _URL_FIELD_NAMES:
                            if k in fields_copy:
                                fields_copy[k] = None
                        explicit_states.setdefault(url_field_key, FieldCoverageState.UNAVAILABLE)
                        url_source = "ungrounded_cleared"
                        ungrounded_note = f"stripped ungrounded URL: {str(raw_url)[:120]}"
                else:
                    grounded_url = str(raw_url).strip()
                    url_grounded = bool(normalize_url(grounded_url))
                    url_source = "caller"

            explicit_id = raw.get("identity") or raw.get("record_identity")
            identity = compute_record_identity(
                fields_copy,
                explicit_identity=str(explicit_id) if explicit_id is not None else None,
                url=grounded_url,
            )

            ordinal = ordinal_offset + idx
            existing = self.records.get(identity)
            if existing is None:
                rec = CollectedRecord(
                    identity=identity,
                    first_ordinal=ordinal,
                    last_ordinal=ordinal,
                    seen_count=1,
                    source_context=search_context,
                    context_keys=[ctx_key] if ctx_key else [],
                )
                self.records[identity] = rec
                self.insertion_order.append(identity)
                inserted += 1
            else:
                rec = existing
                rec.last_ordinal = ordinal
                rec.seen_count += 1
                rec.observed_at = time.time()
                if ctx_key and ctx_key not in rec.context_keys:
                    rec.context_keys.append(ctx_key)
                if search_context is not None and rec.source_context is None:
                    rec.source_context = search_context
                updated += 1

            for fname, val in fields_copy.items():
                self._merge_field(rec, fname, val, explicit_states.get(fname))
            for fname, st in explicit_states.items():
                if fname not in fields_copy:
                    self._merge_field(rec, fname, None, st)

            if grounded_url:
                rec.url = grounded_url
                rec.url_grounded = url_grounded
                rec.url_source = url_source
                for cand in _URL_FIELD_NAMES:
                    if cand in rec.fields or cand in explicit_states or cand == url_field_key:
                        self._merge_field(rec, cand, grounded_url, FieldCoverageState.OBSERVED)
            elif ungrounded_note and ungrounded_note not in rec.notes:
                rec.notes.append(ungrounded_note)
                if not rec.url:
                    rec.url_source = "ungrounded_cleared"

            for fname in tuple(required_fields) + tuple(optional_fields):
                if fname not in rec.field_states:
                    rec.field_states[fname] = FieldCoverageState.NOT_INSPECTED
                    rec.fields.setdefault(fname, None)

        self._detect_duplicate_urls()
        return {
            "inserted": inserted,
            "updated": updated,
            "total_records": len(self.insertion_order),
            "ungrounded_urls_stripped": stripped_here,
            "duplicate_url_warnings": list(self.duplicate_url_warnings),
        }

    def _detect_duplicate_urls(self) -> None:
        by_norm: Dict[str, List[str]] = {}
        listing_urls = {
            normalize_url(ctx.url) for ctx in self.contexts.values() if normalize_url(ctx.url)
        }
        for identity in self.insertion_order:
            rec = self.records[identity]
            norm = normalize_url(rec.url)
            if not norm or norm in listing_urls:
                continue
            by_norm.setdefault(norm, []).append(identity)
        warnings: List[str] = []
        for norm, ids in by_norm.items():
            if len(ids) > 1:
                warnings.append(f"duplicate detail URL shared across {len(ids)} records ({norm}): {', '.join(ids[:4])}")
        self.duplicate_url_warnings = warnings

    def mark_optional_attempt(
        self,
        identity: str,
        field_name: str,
        *,
        value: Any = None,
        state: Optional[FieldCoverageState] = None,
        max_attempts: int = 2,
    ) -> bool:
        rec = self.records.get(identity)
        if rec is None:
            return False
        attempts = rec.optional_attempts.get(field_name, 0) + 1
        rec.optional_attempts[field_name] = attempts
        if value is not None and not _is_empty_value(value):
            self._merge_field(rec, field_name, value, FieldCoverageState.OBSERVED)
            return True
        if state is not None:
            self._merge_field(rec, field_name, None, state)
        if attempts >= max(1, max_attempts):
            cur = rec.field_states.get(field_name)
            if cur not in (FieldCoverageState.OBSERVED, FieldCoverageState.OBSERVED_EMPTY):
                rec.field_states[field_name] = FieldCoverageState.UNAVAILABLE
        return attempts < max(1, max_attempts)

    def should_inspect_optional(
        self,
        identity: str,
        field_name: str,
        *,
        max_attempts: int = 2,
    ) -> bool:
        rec = self.records.get(identity)
        if rec is None:
            return False
        state = rec.field_states.get(field_name, FieldCoverageState.NOT_INSPECTED)
        if state in (
            FieldCoverageState.OBSERVED,
            FieldCoverageState.OBSERVED_EMPTY,
            FieldCoverageState.UNAVAILABLE,
        ):
            return False
        return rec.optional_attempts.get(field_name, 0) < max(1, max_attempts)

    def ordered_records(self) -> List[CollectedRecord]:
        return [self.records[i] for i in self.insertion_order if i in self.records]

    def check_coverage(
        self,
        required_fields: Sequence[str] = (),
        *,
        target_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        counts: Dict[str, int] = {st.value: 0 for st in FieldCoverageState}
        qualifying: List[str] = []
        needs_detail: List[str] = []
        blocked_required: List[Dict[str, Any]] = []

        for identity in self.insertion_order:
            rec = self.records[identity]
            for st in rec.field_states.values():
                counts[st.value] = counts.get(st.value, 0) + 1
            missing = rec.missing_required_fields(required_fields)
            if not missing:
                qualifying.append(identity)
            else:
                inspectable = rec.needs_detail_inspection(required_fields)
                if inspectable:
                    needs_detail.append(identity)
                else:
                    blocked_required.append({"identity": identity, "missing": missing})

        total = len(self.insertion_order)
        target_satisfied = (
            len(qualifying) >= target_count
            if target_count is not None and target_count > 0
            else (total > 0 and len(qualifying) == total)
        )
        return {
            "total_records": total,
            "qualifying_records": len(qualifying),
            "qualifying_identities": qualifying,
            "needs_detail_identities": needs_detail,
            "blocked_required": blocked_required,
            "target_count": target_count,
            "target_satisfied": target_satisfied,
            "state_counts": counts,
            "ungrounded_urls_stripped": self.ungrounded_urls_stripped,
            "duplicate_url_warnings": list(self.duplicate_url_warnings),
            "contexts_count": len(self.contexts),
        }

    def to_compact_report(
        self,
        required_fields: Sequence[str] = (),
        *,
        target_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        cov = self.check_coverage(required_fields, target_count=target_count)
        return {
            "total_records": cov["total_records"],
            "qualifying_records": cov["qualifying_records"],
            "target_count": cov["target_count"],
            "target_satisfied": cov["target_satisfied"],
            "needs_detail_count": len(cov["needs_detail_identities"]),
            "state_counts": cov["state_counts"],
            "ungrounded_urls_stripped": cov["ungrounded_urls_stripped"],
            "duplicate_url_warnings": cov["duplicate_url_warnings"][:5],
        }

    def to_artifact_payload(
        self,
        required_fields: Sequence[str] = (),
        *,
        target_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        cov = self.check_coverage(required_fields, target_count=target_count)
        return {
            "coverage": cov,
            "contexts": {k: v.model_dump() for k, v in self.contexts.items()},
            "records": [rec.model_dump() for rec in self.ordered_records()],
        }
