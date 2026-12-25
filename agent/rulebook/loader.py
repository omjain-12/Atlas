"""Trusted package-scoped loader and process cache for the Atlas rulebook."""

from __future__ import annotations

import hashlib
from importlib import resources
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Dict, Optional

from pydantic import ValidationError

from .models import (
    LoadedPack,
    LoadedRulebook,
    LoadedSkill,
    RulebookLoadError,
    RulebookRegistry,
    RulebookValidationError,
    SkillsRegistry,
)
from .validator import normalize_text, validate_rulebook

_LOGGER = logging.getLogger(__name__)
_LOCK = threading.RLock()
_ACTIVE_RULEBOOK: Optional[LoadedRulebook] = None


def _default_package_root() -> Path:
    ref = resources.files("agent.rulebook")
    return Path(os.fspath(ref))


def _is_strict_mode(strict: Optional[bool] = None) -> bool:
    if strict is not None:
        return strict
    return os.environ.get("ATLAS_ENV", "").strip().lower() != "production"


def _emit_diagnostic(event: str, **data: Any) -> None:
    try:
        from agent.tracer import record_event

        record_event("RULEBOOK", event, **data)
    except Exception:
        pass


def _load_json_file(path: Path, *, label: str) -> Dict[str, Any]:
    if not path.is_file():
        raise RulebookValidationError([f"Missing required rulebook manifest: {label}."])
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RulebookValidationError([f"Invalid JSON in {label}: {exc}"]) from exc
    if not isinstance(payload, dict):
        raise RulebookValidationError([f"Manifest {label} must contain a JSON object."])
    return payload


def _compute_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_rulebook_from_root(package_root: Path) -> LoadedRulebook:
    """Load, parse, validate, and hash a complete rulebook from a package root."""
    raw_registry = _load_json_file(package_root / "registry.json", label="registry.json")
    try:
        registry = RulebookRegistry.model_validate(raw_registry)
    except ValidationError as exc:
        errs = [f"registry.json: {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        raise RulebookValidationError(errs) from exc

    skills_manifest_path = package_root / "skills" / "registry.json"
    if skills_manifest_path.exists():
        raw_skills = _load_json_file(skills_manifest_path, label="skills/registry.json")
        try:
            skills_registry = SkillsRegistry.model_validate(raw_skills)
        except ValidationError as exc:
            errs = [
                f"skills/registry.json: {'.'.join(map(str, e['loc']))}: {e['msg']}"
                for e in exc.errors()
            ]
            raise RulebookValidationError(errs) from exc
    else:
        skills_registry = SkillsRegistry(schema_version=registry.schema_version, skills=())

    parsed_packs, parsed_skills = validate_rulebook(
        registry,
        skills_registry,
        package_root=package_root,
    )

    loaded_packs = []
    for pack_manifest in sorted(registry.packs, key=lambda p: (p.order, p.pack_id)):
        _, blocks, norm_text = parsed_packs[pack_manifest.pack_id]
        loaded_packs.append(
            LoadedPack(
                manifest=pack_manifest,
                rules=blocks,
                normalized_text=norm_text,
                content_hash=_compute_sha256(norm_text),
            )
        )

    loaded_skills = []
    for skill_manifest in sorted(skills_registry.skills, key=lambda s: (s.order, s.skill_id)):
        _, blocks, norm_text = parsed_skills[skill_manifest.skill_id]
        loaded_skills.append(
            LoadedSkill(
                manifest=skill_manifest,
                rules=blocks,
                normalized_text=norm_text,
                content_hash=_compute_sha256(norm_text),
            )
        )

    hash_payload = {
        "schema_version": registry.schema_version,
        "rulebook_version": registry.rulebook_version,
        "registry": registry.model_dump(mode="json"),
        "skills_registry": skills_registry.model_dump(mode="json"),
        "packs": [(p.manifest.pack_id, p.content_hash) for p in loaded_packs],
        "skills": [(s.manifest.skill_id, s.content_hash) for s in loaded_skills],
    }
    rulebook_hash = _compute_sha256(
        normalize_text(json.dumps(hash_payload, sort_keys=True, ensure_ascii=False))
    )

    return LoadedRulebook(
        schema_version=registry.schema_version,
        rulebook_version=registry.rulebook_version,
        rulebook_hash=rulebook_hash,
        registry=registry,
        skills_registry=skills_registry,
        packs=tuple(loaded_packs),
        skills=tuple(loaded_skills),
    )


def get_rulebook() -> LoadedRulebook:
    """Return the process-cached validated rulebook, loading it once if needed."""
    global _ACTIVE_RULEBOOK
    with _LOCK:
        if _ACTIVE_RULEBOOK is not None:
            return _ACTIVE_RULEBOOK
        try:
            loaded = load_rulebook_from_root(_default_package_root())
        except RulebookValidationError:
            raise
        except Exception as exc:
            raise RulebookLoadError(f"Failed to load Atlas rulebook: {exc}") from exc
        _ACTIVE_RULEBOOK = loaded
        return loaded


def reload_rulebook(
    *,
    package_root: Optional[Path] = None,
    strict: Optional[bool] = None,
) -> LoadedRulebook:
    """Explicitly reload and validate the rulebook (for tests and controlled dev workflows)."""
    global _ACTIVE_RULEBOOK
    resolved_root = package_root if package_root is not None else _default_package_root()
    strict_mode = _is_strict_mode(strict)
    with _LOCK:
        try:
            loaded = load_rulebook_from_root(resolved_root)
        except Exception as exc:
            if not strict_mode and _ACTIVE_RULEBOOK is not None:
                _LOGGER.error(
                    "Rulebook reload failed; retaining pinned valid version=%s hash=%s error=%s",
                    _ACTIVE_RULEBOOK.rulebook_version,
                    _ACTIVE_RULEBOOK.rulebook_hash[:12],
                    exc,
                )
                _emit_diagnostic(
                    "reload_failed_retained_previous",
                    retained_version=_ACTIVE_RULEBOOK.rulebook_version,
                    retained_hash=_ACTIVE_RULEBOOK.rulebook_hash,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                return _ACTIVE_RULEBOOK
            if isinstance(exc, RulebookValidationError):
                raise
            raise RulebookLoadError(f"Failed to reload Atlas rulebook: {exc}") from exc
        _ACTIVE_RULEBOOK = loaded
        _emit_diagnostic(
            "reloaded",
            rulebook_version=loaded.rulebook_version,
            rulebook_hash=loaded.rulebook_hash,
            pack_ids=[p.manifest.pack_id for p in loaded.packs],
        )
        return loaded


def reset_rulebook_cache() -> None:
    """Clear the process-cached rulebook (for isolated unit tests only)."""
    global _ACTIVE_RULEBOOK
    with _LOCK:
        _ACTIVE_RULEBOOK = None
