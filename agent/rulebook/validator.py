"""Deterministic validation for Atlas rulebook registries, paths, markdown rules, and trust invariants."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import (
    AgentScope,
    EnforcementClass,
    PackManifestEntry,
    ParsedRuleBlock,
    RulebookRegistry,
    RulebookValidationError,
    RuleCategory,
    RuleManifestEntry,
    RulePhase,
    RuleSeverity,
    SkillManifestEntry,
    SkillsRegistry,
)

SUPPORTED_SCHEMA_VERSION = 1
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$")
_RULE_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]*-\d{3,}$")
_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_SKILL_ID_RE = re.compile(r"^[a-z][a-z0-9_/-]*$")
_RULE_HEADING_RE = re.compile(r"^###\s+\[([A-Z][A-Z0-9_]*-\d{3,})\]\s+(.+?)\s*$")
_ANY_H3_RE = re.compile(r"^###\s+(.+?)\s*$")
_PACK_TITLE_RE = re.compile(r"^#\s+.+$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_SECURITY_CATEGORIES = {
    RuleCategory.PERMISSION,
    RuleCategory.AUTHORIZATION,
    RuleCategory.SECURITY,
}

# Detect dynamic interpolation placeholders while allowing literal JSON like {"key": true}
# and PowerShell splat/hash syntax like @{"col": ...}.
_FORBIDDEN_PLACEHOLDER_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("mustache template marker", re.compile(r"\{\{.*?\}\}")),
    ("shell template marker", re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")),
    ("erb/asp template marker", re.compile(r"<%.*?%>")),
    ("windows env variable marker", re.compile(r"%[A-Z][A-Z0-9_]{1,}%")),
    ("dynamic format placeholder", re.compile(r"(?<![@{\"'])\{[A-Za-z_][A-Za-z0-9_]*\}(?!\})")),
)

_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI-style secret key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("GitHub classic PAT", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b")),
    ("AWS access key ID", re.compile(r"\bAKIA[A-Z0-9]{16}\b")),
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("literal bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b")),
    (
        "literal credential assignment",
        re.compile(
            r"""(?i)\b(?:api_key|apikey|password|passwd|secret_key|access_token|refresh_token)\s*[:=]\s*["'][^"'\s]{4,}["']"""
        ),
    ),
)


def normalize_text(text: str) -> str:
    """Normalize line endings and strip trailing horizontal whitespace per line."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    return "\n".join(lines).strip()


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt" and path.exists():
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
    except OSError:
        return True
    return False


def resolve_trusted_relative_path(
    package_root: Path,
    relative_path: str,
    *,
    allowed_prefix: str,
) -> Path:
    """Resolve a registry path strictly inside `package_root / allowed_prefix`."""
    raw = str(relative_path or "").strip()
    if not raw:
        raise RulebookValidationError(["Rulebook path cannot be empty."])
    if "\x00" in raw or "\\" in raw or ":" in raw or "://" in raw:
        raise RulebookValidationError([f"Invalid rulebook path '{raw}': only relative POSIX paths are allowed."])
    if raw.startswith("/"):
        raise RulebookValidationError([f"Absolute rulebook path is forbidden: '{raw}'."])

    posix = PurePosixPath(raw)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise RulebookValidationError([f"Path traversal or empty segment is forbidden in '{raw}'."])
    if not raw.startswith(allowed_prefix):
        raise RulebookValidationError([f"Path '{raw}' must remain inside '{allowed_prefix}'."])
    if posix.suffix.lower() != ".md":
        raise RulebookValidationError([f"Pack/skill file '{raw}' must be a .md file."])

    base_real = Path(os.path.realpath(str(package_root)))
    probe = package_root
    for part in posix.parts:
        probe = probe / part
        if probe.exists() and _is_reparse_or_symlink(probe):
            raise RulebookValidationError([f"Symlinks or junctions are forbidden in rulebook path '{raw}'."])

    target = Path(os.path.realpath(str(package_root.joinpath(*posix.parts))))
    try:
        if os.path.commonpath([str(base_real), str(target)]) != str(base_real):
            raise RulebookValidationError([f"Path '{raw}' escapes the rulebook package root."])
    except ValueError as exc:
        raise RulebookValidationError([f"Path '{raw}' escapes the rulebook package root."]) from exc

    allowed_root = Path(os.path.realpath(str(package_root.joinpath(*PurePosixPath(allowed_prefix).parts))))
    try:
        if os.path.commonpath([str(allowed_root), str(target)]) != str(allowed_root):
            raise RulebookValidationError([f"Path '{raw}' escapes '{allowed_prefix}'."])
    except ValueError as exc:
        raise RulebookValidationError([f"Path '{raw}' escapes '{allowed_prefix}'."]) from exc

    if not target.is_file():
        raise RulebookValidationError([f"Rulebook markdown file not found: '{raw}'."])
    return target


def scan_for_secrets(text: str, *, source_label: str) -> List[str]:
    """Return deterministic findings if rulebook text contains secret-like literals."""
    errors: List[str] = []
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            errors.append(f"{source_label}: suspected {label} detected in rulebook source.")
    return errors


def scan_for_placeholders(text: str, *, source_label: str) -> List[str]:
    """Return errors if static rulebook text contains unescaped dynamic placeholders."""
    errors: List[str] = []
    for label, pattern in _FORBIDDEN_PLACEHOLDER_PATTERNS:
        match = pattern.search(text)
        if match:
            errors.append(
                f"{source_label}: forbidden {label} ({match.group(0)!r}) in static rulebook text."
            )
    return errors


def parse_rule_markdown(raw_text: str, *, source_label: str) -> Tuple[ParsedRuleBlock, ...]:
    """Parse machine-checkable `### [RULE-ID] Title` blocks without silently skipping prose."""
    cleaned = _HTML_COMMENT_RE.sub("", raw_text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = cleaned.split("\n")

    seen_ids: Set[str] = set()
    seen_title = False
    current_id: Optional[str] = None
    current_title: Optional[str] = None
    current_lines: List[str] = []
    blocks: List[ParsedRuleBlock] = []
    errors: List[str] = []

    def _flush() -> None:
        if current_id is None or current_title is None:
            return
        body = "\n".join(current_lines).strip()
        if not body:
            errors.append(f"{source_label}: rule [{current_id}] has an empty body.")
        blocks.append(ParsedRuleBlock(rule_id=current_id, title=current_title, body=body))

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip()
        rule_match = _RULE_HEADING_RE.match(line)
        if rule_match:
            _flush()
            rule_id, title = rule_match.group(1), rule_match.group(2).strip()
            if rule_id in seen_ids:
                errors.append(f"{source_label}:{line_no}: duplicate rule ID [{rule_id}] in markdown.")
            seen_ids.add(rule_id)
            current_id = rule_id
            current_title = title
            current_lines = []
            continue

        h3_match = _ANY_H3_RE.match(line)
        if h3_match:
            errors.append(
                f"{source_label}:{line_no}: heading '### {h3_match.group(1)}' is missing a valid [RULE-ID] tag."
            )
            continue

        if current_id is None:
            stripped = line.strip()
            if not stripped:
                continue
            if not seen_title and _PACK_TITLE_RE.match(stripped):
                seen_title = True
                continue
            errors.append(
                f"{source_label}:{line_no}: untagged prose outside any [RULE-ID] block: {stripped[:80]!r}."
            )
            continue

        current_lines.append(line)

    _flush()
    if not blocks and not errors:
        errors.append(f"{source_label}: markdown file contains no rule blocks.")
    if errors:
        raise RulebookValidationError(errors)
    return tuple(blocks)


def _validate_rule_entry(
    rule: RuleManifestEntry,
    *,
    container_label: str,
    container_cache_stable: bool,
    is_skill: bool,
) -> List[str]:
    errors: List[str] = []
    if not _RULE_ID_RE.match(rule.id):
        errors.append(f"{container_label}: invalid rule ID '{rule.id}'.")
    if not rule.title.strip():
        errors.append(f"{container_label}: rule '{rule.id}' must have a non-empty title.")
    if not rule.phases:
        errors.append(f"{container_label}: rule '{rule.id}' must declare at least one phase.")

    if rule.enforcement in {
        EnforcementClass.RUNTIME,
        EnforcementClass.TOOL_GUARDRAIL,
        EnforcementClass.APPROVAL,
    } and not (rule.runtime_owner or "").strip():
        errors.append(
            f"{container_label}: rule '{rule.id}' with enforcement='{rule.enforcement.value}' must declare runtime_owner."
        )

    is_security_or_critical = (
        rule.severity == RuleSeverity.CRITICAL
        or rule.security
        or rule.category in _SECURITY_CATEGORIES
    )
    if is_security_or_critical:
        if rule.enforcement == EnforcementClass.PROMPT:
            errors.append(
                f"{container_label}: critical/security rule '{rule.id}' cannot use enforcement='prompt'."
            )
        if not (rule.runtime_owner or "").strip():
            errors.append(
                f"{container_label}: critical/security rule '{rule.id}' must declare a non-empty runtime_owner."
            )

    if container_cache_stable:
        if rule.enforcement == EnforcementClass.DYNAMIC_CONTEXT or not rule.cache_stable:
            errors.append(
                f"{container_label}: rule '{rule.id}' is dynamic/non-cacheable inside a cache_stable container."
            )

    if not is_skill:
        if rule.enforcement in {EnforcementClass.SKILL, EnforcementClass.DOCUMENTATION}:
            errors.append(
                f"{container_label}: rule '{rule.id}' has enforcement='{rule.enforcement.value}', which is invalid in a runtime pack."
            )
    else:
        if rule.enforcement == EnforcementClass.DOCUMENTATION:
            errors.append(
                f"{container_label}: skill rule '{rule.id}' cannot use enforcement='documentation'."
            )
        if rule.category in {RuleCategory.PERMISSION, RuleCategory.AUTHORIZATION}:
            errors.append(
                f"{container_label}: skill rule '{rule.id}' cannot declare category='{rule.category.value}'."
            )
    return errors


def _validate_blocks_against_manifest(
    *,
    source_label: str,
    manifest_rules: Sequence[RuleManifestEntry],
    parsed_blocks: Sequence[ParsedRuleBlock],
    allow_placeholders_for_dynamic: bool = False,
) -> List[str]:
    errors: List[str] = []
    block_by_id = {b.rule_id: b for b in parsed_blocks}
    active_rules = [r for r in manifest_rules if not r.deprecated]
    active_ids = {r.id for r in active_rules}
    parsed_ids = {b.rule_id for b in parsed_blocks}

    missing_in_md = sorted(active_ids - parsed_ids)
    extra_in_md = sorted(parsed_ids - active_ids)
    if missing_in_md:
        errors.append(f"{source_label}: rule(s) missing from markdown: {', '.join(missing_in_md)}.")
    if extra_in_md:
        errors.append(f"{source_label}: undeclared rule(s) in markdown: {', '.join(extra_in_md)}.")

    for rule in active_rules:
        block = block_by_id.get(rule.id)
        if block is None:
            continue
        if block.title != rule.title.strip():
            errors.append(
                f"{source_label}: title mismatch for [{rule.id}] (registry={rule.title!r}, markdown={block.title!r})."
            )
        errors.extend(scan_for_secrets(block.body, source_label=f"{source_label}[{rule.id}]"))
        if not allow_placeholders_for_dynamic:
            errors.extend(scan_for_placeholders(block.body, source_label=f"{source_label}[{rule.id}]"))
    return errors


def validate_rulebook(
    registry: RulebookRegistry,
    skills_registry: SkillsRegistry,
    *,
    package_root: Path,
) -> Tuple[Dict[str, Tuple[Path, Tuple[ParsedRuleBlock, ...], str]], Dict[str, Tuple[Path, Tuple[ParsedRuleBlock, ...], str]]]:
    """Validate registry schema, paths, security constraints, and markdown packs/skills."""
    errors: List[str] = []

    if registry.schema_version != SUPPORTED_SCHEMA_VERSION:
        errors.append(
            f"Unsupported rulebook schema_version={registry.schema_version} (expected {SUPPORTED_SCHEMA_VERSION})."
        )
    if not _SEMVER_RE.match(registry.rulebook_version):
        errors.append(f"Invalid semantic rulebook_version={registry.rulebook_version!r}.")
    if skills_registry.schema_version != SUPPORTED_SCHEMA_VERSION:
        errors.append(
            f"Unsupported skills schema_version={skills_registry.schema_version} (expected {SUPPORTED_SCHEMA_VERSION})."
        )

    seen_pack_ids: Set[str] = set()
    seen_orders: Set[int] = set()
    seen_rule_ids: Set[str] = set()
    parsed_packs: Dict[str, Tuple[Path, Tuple[ParsedRuleBlock, ...], str]] = {}

    core_pack: Optional[PackManifestEntry] = None
    for pack in registry.packs:
        if not _PACK_ID_RE.match(pack.pack_id):
            errors.append(f"Invalid pack_id '{pack.pack_id}'.")
        if pack.pack_id in seen_pack_ids:
            errors.append(f"Duplicate pack_id '{pack.pack_id}'.")
        seen_pack_ids.add(pack.pack_id)

        if pack.order in seen_orders:
            errors.append(f"Duplicate pack order {pack.order} on pack '{pack.pack_id}'.")
        seen_orders.add(pack.order)

        if not pack.agent_types:
            errors.append(f"Pack '{pack.pack_id}' must declare at least one agent_type.")
        if not pack.phases:
            errors.append(f"Pack '{pack.pack_id}' must declare at least one phase.")
        if not pack.rules:
            errors.append(f"Pack '{pack.pack_id}' must declare at least one rule.")
        if pack.pack_id == "core":
            core_pack = pack

        for rule in pack.rules:
            if rule.id in seen_rule_ids:
                errors.append(f"Duplicate rule ID '{rule.id}' across rulebook.")
            seen_rule_ids.add(rule.id)
            errors.extend(
                _validate_rule_entry(
                    rule,
                    container_label=f"pack:{pack.pack_id}",
                    container_cache_stable=pack.cache_stable,
                    is_skill=False,
                )
            )

        try:
            pack_path = resolve_trusted_relative_path(package_root, pack.path, allowed_prefix="packs/")
            raw_text = pack_path.read_text(encoding="utf-8")
            blocks = parse_rule_markdown(raw_text, source_label=pack.path)
            errors.extend(
                _validate_blocks_against_manifest(
                    source_label=pack.path,
                    manifest_rules=pack.rules,
                    parsed_blocks=blocks,
                    allow_placeholders_for_dynamic=not pack.cache_stable,
                )
            )
            parsed_packs[pack.pack_id] = (pack_path, blocks, normalize_text(raw_text))
        except RulebookValidationError as exc:
            errors.extend(exc.errors)
        except OSError as exc:
            errors.append(f"Failed reading pack '{pack.path}': {exc}")

    if core_pack is None:
        errors.append("Required 'core' pack is missing from registry.")
    else:
        if not core_pack.required:
            errors.append("The 'core' pack must set required=true.")
        if not core_pack.cache_stable:
            errors.append("The 'core' pack must be cache_stable=true.")
        if set(core_pack.agent_types) != set(AgentScope):
            errors.append("The 'core' pack must apply to all agent_types (main, browser, desktop).")
        if RulePhase.ANY not in core_pack.phases:
            errors.append("The 'core' pack must apply to phase '*'.")

    for dep in registry.deprecated_rules:
        if dep.rule_id in seen_rule_ids:
            errors.append(f"Deprecated rule '{dep.rule_id}' must not also be active in packs.")

    seen_skill_ids: Set[str] = set()
    parsed_skills: Dict[str, Tuple[Path, Tuple[ParsedRuleBlock, ...], str]] = {}
    for skill in skills_registry.skills:
        if not _SKILL_ID_RE.match(skill.skill_id):
            errors.append(f"Invalid skill_id '{skill.skill_id}'.")
        if skill.skill_id in seen_skill_ids:
            errors.append(f"Duplicate skill_id '{skill.skill_id}'.")
        seen_skill_ids.add(skill.skill_id)
        if not skill.agent_types:
            errors.append(f"Skill '{skill.skill_id}' must declare at least one agent_type.")
        if not skill.phases:
            errors.append(f"Skill '{skill.skill_id}' must declare at least one phase.")
        if not skill.rules:
            errors.append(f"Skill '{skill.skill_id}' must declare at least one rule.")
        if not skill.required_evidence.strip():
            errors.append(f"Skill '{skill.skill_id}' must declare required_evidence.")
        if not skill.failure_signs:
            errors.append(f"Skill '{skill.skill_id}' must declare failure_signs.")

        for rule in skill.rules:
            if rule.id in seen_rule_ids:
                errors.append(f"Duplicate rule ID '{rule.id}' across rulebook/skills.")
            seen_rule_ids.add(rule.id)
            errors.extend(
                _validate_rule_entry(
                    rule,
                    container_label=f"skill:{skill.skill_id}",
                    container_cache_stable=skill.cache_stable,
                    is_skill=True,
                )
            )

        try:
            skill_path = resolve_trusted_relative_path(package_root, skill.path, allowed_prefix="skills/")
            raw_text = skill_path.read_text(encoding="utf-8")
            blocks = parse_rule_markdown(raw_text, source_label=skill.path)
            errors.extend(
                _validate_blocks_against_manifest(
                    source_label=skill.path,
                    manifest_rules=skill.rules,
                    parsed_blocks=blocks,
                    allow_placeholders_for_dynamic=not skill.cache_stable,
                )
            )
            parsed_skills[skill.skill_id] = (skill_path, blocks, normalize_text(raw_text))
        except RulebookValidationError as exc:
            errors.extend(exc.errors)
        except OSError as exc:
            errors.append(f"Failed reading skill '{skill.path}': {exc}")

    if errors:
        raise RulebookValidationError(errors)

    return parsed_packs, parsed_skills
