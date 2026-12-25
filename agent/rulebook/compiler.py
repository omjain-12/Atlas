"""Deterministic compiler assembling static role/phase prefixes from the trusted rulebook."""

from __future__ import annotations

import hashlib
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .loader import get_rulebook
from .models import (
    AgentScope,
    CompiledPrompt,
    LoadedPack,
    LoadedRulebook,
    LoadedSkill,
    RulebookValidationError,
    RuleManifestEntry,
    RulePhase,
)

_COMPILE_LOCK = threading.RLock()
_COMPILE_CACHE: Dict[Tuple[Any, ...], CompiledPrompt] = {}
_MAX_COMPILE_CACHE = 128


def _coerce_agent_scope(value: AgentScope | str) -> AgentScope:
    if isinstance(value, AgentScope):
        return value
    raw = str(value or "").strip().lower()
    try:
        return AgentScope(raw)
    except ValueError as exc:
        raise RulebookValidationError([f"Unknown agent_type '{value}'."]) from exc


def _coerce_phase(value: RulePhase | str) -> RulePhase:
    if isinstance(value, RulePhase):
        return value
    raw = str(value or "*").strip().lower()
    try:
        return RulePhase(raw)
    except ValueError as exc:
        raise RulebookValidationError([f"Unknown phase '{value}'."]) from exc


def _pack_matches(pack: LoadedPack, agent_type: AgentScope, phase: RulePhase) -> bool:
    if not pack.manifest.cache_stable:
        return False
    if agent_type not in pack.manifest.agent_types:
        return False
    if pack.manifest.pack_id == "verification" and phase not in {
        RulePhase.VERIFICATION,
        RulePhase.EVALUATION,
    }:
        return False
    return (RulePhase.ANY in pack.manifest.phases) or (phase in pack.manifest.phases)


def _rule_matches(rule: RuleManifestEntry, phase: RulePhase) -> bool:
    if rule.deprecated or not rule.cache_stable:
        return False
    return (RulePhase.ANY in rule.phases) or (phase in rule.phases)


def _render_rules_section(
    *,
    header: str,
    manifest_rules: Sequence[RuleManifestEntry],
    block_map: Dict[str, Any],
    phase: RulePhase,
    included_rule_ids: List[str],
) -> Optional[str]:
    lines: List[str] = []
    for rule in manifest_rules:
        if not _rule_matches(rule, phase):
            continue
        block = block_map.get(rule.id)
        if block is None:
            continue
        included_rule_ids.append(rule.id)
        lines.append(f"[{rule.id}] {block.title}\n{block.body}")
    if not lines:
        return None
    return f"## {header}\n" + "\n\n".join(lines)


def compile_prompt(
    agent_type: AgentScope | str,
    phase: RulePhase | str = RulePhase.ANY,
    *,
    rulebook: Optional[LoadedRulebook] = None,
    skill_ids: Sequence[str] = (),
    tools_spec: str = "",
    tool_schema_hash: str = "",
    provider_meta: Optional[Dict[str, Any]] = None,
) -> CompiledPrompt:
    """Deterministically compile an immutable role- and phase-specific static prefix."""
    del provider_meta  # Reserved solely for downstream capability decisions, never prompt text.
    scope = _coerce_agent_scope(agent_type)
    resolved_phase = _coerce_phase(phase)
    active_rulebook = rulebook if rulebook is not None else get_rulebook()

    normalized_skills = tuple(dict.fromkeys(str(s).strip() for s in skill_ids if str(s).strip()))
    canonical_tools = tools_spec.strip() if isinstance(tools_spec, str) else ""
    raw_tool_hash = tool_schema_hash.strip() if isinstance(tool_schema_hash, str) else ""
    computed_tool_hash = (
        raw_tool_hash
        or (hashlib.sha256(canonical_tools.encode("utf-8")).hexdigest()[:16] if canonical_tools else "")
    )

    cache_key = (
        active_rulebook.rulebook_hash,
        scope.value,
        resolved_phase.value,
        normalized_skills,
        computed_tool_hash,
        canonical_tools,
    )
    with _COMPILE_LOCK:
        cached = _COMPILE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    core_pack = active_rulebook.get_pack("core")
    if core_pack is None or not core_pack.manifest.cache_stable:
        raise RulebookValidationError(["Required cache-stable 'core' pack is unavailable."])

    agent_packs = [
        pack
        for pack in active_rulebook.packs
        if pack.manifest.pack_id not in {"core", "verification"}
        and _pack_matches(pack, scope, resolved_phase)
    ]
    phase_packs = [
        pack
        for pack in active_rulebook.packs
        if pack.manifest.pack_id == "verification"
        and _pack_matches(pack, scope, resolved_phase)
    ]
    ordered_packs: List[LoadedPack] = [core_pack, *agent_packs, *phase_packs]

    selected_skills: List[LoadedSkill] = []
    for sid in normalized_skills:
        skill = active_rulebook.get_skill(sid)
        if skill is None:
            raise RulebookValidationError([f"Unknown or untrusted skill_id requested: '{sid}'."])
        if not skill.manifest.cache_stable:
            raise RulebookValidationError([f"Skill '{sid}' is not cache_stable."])
        if scope not in skill.manifest.agent_types:
            raise RulebookValidationError(
                [f"Skill '{sid}' is not permitted for agent_type='{scope.value}'."]
            )
        if RulePhase.ANY not in skill.manifest.phases and resolved_phase not in skill.manifest.phases:
            raise RulebookValidationError(
                [f"Skill '{sid}' is not permitted for phase='{resolved_phase.value}'."]
            )
        selected_skills.append(skill)
    selected_skills.sort(key=lambda s: (s.manifest.order, s.manifest.skill_id))

    sections: List[str] = []
    pack_ids: List[str] = []
    rule_ids: List[str] = []
    compiled_skill_ids: List[str] = []

    for pack in ordered_packs:
        rendered = _render_rules_section(
            header=f"Atlas {pack.manifest.pack_id.title()} Rules",
            manifest_rules=pack.manifest.rules,
            block_map=pack.rule_map(),
            phase=resolved_phase,
            included_rule_ids=rule_ids,
        )
        if rendered:
            sections.append(rendered)
            pack_ids.append(pack.manifest.pack_id)

    for skill in selected_skills:
        rendered = _render_rules_section(
            header=f"Skill Procedure: {skill.manifest.title}",
            manifest_rules=skill.manifest.rules,
            block_map=skill.rule_map(),
            phase=resolved_phase,
            included_rule_ids=rule_ids,
        )
        if rendered:
            sections.append(rendered)
            compiled_skill_ids.append(skill.manifest.skill_id)

    if canonical_tools:
        sections.append(f"Registered tools:\n{canonical_tools}")

    system_text = "\n\n".join(sections)
    static_chars = len(system_text)
    estimated_tokens = max(1, (static_chars + 3) // 4) if system_text else 0

    prefix_material = "|".join(
        [
            active_rulebook.rulebook_version,
            active_rulebook.rulebook_hash,
            scope.value,
            ",".join(pack_ids),
            ",".join(rule_ids),
            ",".join(compiled_skill_ids),
            computed_tool_hash,
            hashlib.sha256(system_text.encode("utf-8")).hexdigest(),
        ]
    )
    cache_prefix_key = hashlib.sha256(prefix_material.encode("utf-8")).hexdigest()[:32]

    compiled = CompiledPrompt(
        agent_type=scope,
        phase=resolved_phase,
        system_text=system_text,
        pack_ids=tuple(pack_ids),
        rule_ids=tuple(rule_ids),
        skill_ids=tuple(compiled_skill_ids),
        rulebook_version=active_rulebook.rulebook_version,
        rulebook_hash=active_rulebook.rulebook_hash,
        tool_schema_hash=computed_tool_hash,
        static_chars=static_chars,
        estimated_tokens=estimated_tokens,
        cache_prefix_key=cache_prefix_key,
    )

    with _COMPILE_LOCK:
        if len(_COMPILE_CACHE) >= _MAX_COMPILE_CACHE:
            oldest = next(iter(_COMPILE_CACHE))
            _COMPILE_CACHE.pop(oldest, None)
        _COMPILE_CACHE[cache_key] = compiled
    return compiled


def clear_compile_cache() -> None:
    """Clear compiled static prompt cache (primarily for tests)."""
    with _COMPILE_LOCK:
        _COMPILE_CACHE.clear()
