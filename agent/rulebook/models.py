"""Immutable data models and exceptions for the Atlas trusted runtime rulebook."""

from __future__ import annotations

from enum import Enum
from typing import Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field


class AgentScope(str, Enum):
    MAIN = "main"
    BROWSER = "browser"
    DESKTOP = "desktop"


class RulePhase(str, Enum):
    ANY = "*"
    PLANNING = "planning"
    CONTINUATION = "continuation"
    REPLANNING = "replanning"
    EXECUTION = "execution"
    EVALUATION = "evaluation"
    VERIFICATION = "verification"
    SYNTHESIS = "synthesis"
    TASK_INTERPRETATION = "task_interpretation"
    HUMAN_INTERPRETATION = "human_interpretation"
    COMPRESSION = "compression"
    RECOVERY = "recovery"
    EXTRACTION = "extraction"


class EnforcementClass(str, Enum):
    RUNTIME = "runtime"
    TOOL_GUARDRAIL = "tool_guardrail"
    APPROVAL = "approval"
    PROMPT = "prompt"
    DYNAMIC_CONTEXT = "dynamic_context"
    SKILL = "skill"
    DOCUMENTATION = "documentation"


class RuleSeverity(str, Enum):
    ADVISORY = "advisory"
    IMPORTANT = "important"
    CRITICAL = "critical"


class RuleCategory(str, Enum):
    GENERAL = "general"
    PERMISSION = "permission"
    AUTHORIZATION = "authorization"
    SECURITY = "security"
    SAFETY = "safety"
    FORMAT = "format"
    GROUNDING = "grounding"
    ORCHESTRATION = "orchestration"
    WORKFLOW = "workflow"
    VERIFICATION = "verification"


class RulebookError(RuntimeError):
    """Base error for trusted rulebook loading, validation, and compilation."""


class RulebookValidationError(RulebookError):
    """Raised when a rulebook registry or markdown pack fails validation."""

    def __init__(self, errors: Tuple[str, ...] | list[str]) -> None:
        self.errors = tuple(dict.fromkeys(str(err) for err in errors if str(err).strip()))
        joined = "; ".join(self.errors) or "Invalid rulebook configuration."
        super().__init__(f"Rulebook validation failed: {joined}")


class RulebookLoadError(RulebookError):
    """Raised when the rulebook cannot be loaded and no valid cached rulebook exists."""


class RuleManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    title: str
    enforcement: EnforcementClass
    severity: RuleSeverity
    category: RuleCategory = RuleCategory.GENERAL
    security: bool = False
    cache_stable: bool = True
    phases: Tuple[RulePhase, ...] = (RulePhase.ANY,)
    runtime_owner: Optional[str] = None
    test_ids: Tuple[str, ...] = ()
    deprecated: bool = False


class PackManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pack_id: str
    path: str
    order: int
    agent_types: Tuple[AgentScope, ...]
    phases: Tuple[RulePhase, ...] = (RulePhase.ANY,)
    cache_stable: bool = True
    required: bool = False
    rules: Tuple[RuleManifestEntry, ...]


class DeprecatedRuleRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str
    replaced_by: Optional[str] = None
    since_version: str
    note: str = ""


class RulebookRegistry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    rulebook_version: str
    packs: Tuple[PackManifestEntry, ...]
    deprecated_rules: Tuple[DeprecatedRuleRecord, ...] = ()


class SkillManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    skill_id: str
    title: str
    path: str
    agent_types: Tuple[AgentScope, ...]
    phases: Tuple[RulePhase, ...] = (RulePhase.ANY,)
    order: int = 100
    cache_stable: bool = True
    applicability_keywords: Tuple[str, ...] = ()
    required_evidence: str = ""
    failure_signs: Tuple[str, ...] = ()
    rules: Tuple[RuleManifestEntry, ...]


class SkillsRegistry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    skills: Tuple[SkillManifestEntry, ...] = ()


class ParsedRuleBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str
    title: str
    body: str


class LoadedPack(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: PackManifestEntry
    rules: Tuple[ParsedRuleBlock, ...]
    normalized_text: str
    content_hash: str

    def rule_map(self) -> dict[str, ParsedRuleBlock]:
        return {rule.rule_id: rule for rule in self.rules}


class LoadedSkill(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: SkillManifestEntry
    rules: Tuple[ParsedRuleBlock, ...]
    normalized_text: str
    content_hash: str

    def rule_map(self) -> dict[str, ParsedRuleBlock]:
        return {rule.rule_id: rule for rule in self.rules}


class LoadedRulebook(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    rulebook_version: str
    rulebook_hash: str
    registry: RulebookRegistry
    skills_registry: SkillsRegistry
    packs: Tuple[LoadedPack, ...]
    skills: Tuple[LoadedSkill, ...] = ()

    def get_pack(self, pack_id: str) -> Optional[LoadedPack]:
        for pack in self.packs:
            if pack.manifest.pack_id == pack_id:
                return pack
        return None

    def get_skill(self, skill_id: str) -> Optional[LoadedSkill]:
        for skill in self.skills:
            if skill.manifest.skill_id == skill_id:
                return skill
        return None


class CompiledPrompt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_type: AgentScope
    phase: RulePhase
    system_text: str
    pack_ids: Tuple[str, ...]
    rule_ids: Tuple[str, ...]
    skill_ids: Tuple[str, ...] = ()
    rulebook_version: str
    rulebook_hash: str
    tool_schema_hash: str = ""
    static_chars: int
    estimated_tokens: int
    cache_prefix_key: str
