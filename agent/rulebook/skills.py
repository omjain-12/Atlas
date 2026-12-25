"""Bounded, trusted skill selection from the compiled skills registry only."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from capabilities.runtime_flags import flag_enabled

from .loader import get_rulebook
from .models import AgentScope, LoadedRulebook, LoadedSkill, RulePhase

_LOGGER = logging.getLogger(__name__)
MAX_SELECTED_SKILLS_HARD_CAP = 3


def _emit_skill_event(event: str, **data: Any) -> None:
    try:
        from agent.tracer import record_event

        record_event("SKILL", event, **data)
    except Exception:
        pass
    try:
        from browser_agent import trace_viewer

        trace_viewer.record_event("SKILL", event, **data)
    except Exception:
        pass
    try:
        from desktop_agent import tracer as desktop_tracer

        desktop_tracer.record_event("SKILL", event, **data)
    except Exception:
        pass


def _coerce_scope(value: AgentScope | str) -> Optional[AgentScope]:
    if isinstance(value, AgentScope):
        return value
    try:
        return AgentScope(str(value or "").strip().lower())
    except ValueError:
        return None


def _coerce_phase(value: RulePhase | str) -> Optional[RulePhase]:
    if isinstance(value, RulePhase):
        return value
    try:
        return RulePhase(str(value or "*").strip().lower())
    except ValueError:
        return None


def _skill_permitted(skill: LoadedSkill, scope: AgentScope, phase: RulePhase) -> bool:
    manifest = skill.manifest
    if not manifest.cache_stable:
        return False
    if scope not in manifest.agent_types:
        return False
    return (RulePhase.ANY in manifest.phases) or (phase in manifest.phases)


def _count_keyword_matches(keywords: Sequence[str], text: str) -> int:
    if not keywords or not text:
        return 0
    hits = 0
    for kw in keywords:
        term = str(kw or "").strip().lower()
        if not term:
            continue
        pattern = r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])"
        if re.search(pattern, text):
            hits += 1
    return hits


def select_trusted_skills(
    agent_type: AgentScope | str,
    phase: RulePhase | str = RulePhase.EXECUTION,
    *,
    rulebook: Optional[LoadedRulebook] = None,
    explicit_skill_ids: Sequence[str] = (),
    task_text: str = "",
    context: Optional[Dict[str, Any]] = None,
    max_skills: int = 2,
) -> Tuple[str, ...]:
    """Select at most `max_skills` trusted skill IDs permitted for agent_type and phase.

    - Resolves strictly against `rulebook.skills` from the trusted package registry.
    - Rejects/ignores arbitrary file paths, URLs, unknown IDs, or cross-agent skill names.
    - Matches keywords only against trusted task metadata (`task_text`), never untrusted web/file/tool prose.
    - Returns `()` cleanly when no skill applies so agents fall back to normal reasoning.
    """
    if not flag_enabled("ATLAS_RULEBOOK_ENABLED", True) or not flag_enabled("ATLAS_SKILLS_ENABLED", True):
        return ()

    scope = _coerce_scope(agent_type)
    resolved_phase = _coerce_phase(phase)
    if scope is None or resolved_phase is None:
        return ()

    bound = max(0, min(int(max_skills), MAX_SELECTED_SKILLS_HARD_CAP))
    if bound == 0:
        return ()

    active_rb = rulebook if rulebook is not None else get_rulebook()
    selected: List[str] = []
    rejected: List[str] = []

    raw_explicit: List[str] = list(explicit_skill_ids or ())
    if isinstance(context, dict) and isinstance(context.get("skill_ids"), (list, tuple)):
        raw_explicit.extend(str(item) for item in context["skill_ids"])

    for raw_sid in raw_explicit:
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        skill = active_rb.get_skill(sid)
        if skill is None or not _skill_permitted(skill, scope, resolved_phase):
            rejected.append(sid)
            _LOGGER.warning(
                "Rejected untrusted/out-of-scope skill request %r for agent=%s phase=%s",
                sid,
                scope.value,
                resolved_phase.value,
            )
            continue
        if sid not in selected:
            selected.append(sid)
        if len(selected) >= bound:
            break

    if len(selected) < bound and task_text:
        normalized_task = " ".join(str(task_text).lower().split())
        scored: List[Tuple[int, int, str]] = []
        for skill in active_rb.skills:
            sid = skill.manifest.skill_id
            if sid in selected or not _skill_permitted(skill, scope, resolved_phase):
                continue
            hits = _count_keyword_matches(skill.manifest.applicability_keywords, normalized_task)
            if hits > 0:
                scored.append((-hits, skill.manifest.order, sid))
        scored.sort()
        for _, _, sid in scored:
            if len(selected) >= bound:
                break
            selected.append(sid)

    result = tuple(selected[:bound])
    if result or rejected:
        _emit_skill_event(
            "skills_selected",
            agent_type=scope.value,
            llm_phase=resolved_phase.value,
            selected_skill_ids=list(result),
            rejected_skill_ids=rejected,
        )
    return result
