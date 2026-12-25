"""Shared usage-telemetry extraction and trace metadata helpers for Atlas LLM calls."""

from __future__ import annotations

from typing import Any, Dict, Optional

from .models import CompiledPrompt


def _read_attr_or_key(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _to_optional_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def extract_usage_telemetry(usage_obj: Any) -> Dict[str, Any]:
    """Extract normalized token counts while distinguishing unknown vs zero cache hits."""
    if usage_obj is None:
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "cached_tokens_known": False,
            "cache_status": "unknown",
            "cache_write_tokens": None,
            "reasoning_tokens": 0,
            "raw_usage": None,
        }

    prompt_details = _read_attr_or_key(usage_obj, "prompt_tokens_details")
    completion_details = _read_attr_or_key(usage_obj, "completion_tokens_details")
    raw_usage: Optional[Dict[str, Any]] = None
    if hasattr(usage_obj, "model_dump"):
        try:
            dumped = usage_obj.model_dump()
            if isinstance(dumped, dict):
                raw_usage = dumped
        except Exception:
            raw_usage = None
    elif isinstance(usage_obj, dict):
        raw_usage = dict(usage_obj)

    cached_raw = _read_attr_or_key(prompt_details, "cached_tokens")
    if cached_raw is None:
        cached_raw = _read_attr_or_key(usage_obj, "cache_read_input_tokens")
    if cached_raw is None:
        cached_raw = _read_attr_or_key(usage_obj, "cached_content_token_count")
    cached_opt = _to_optional_int(cached_raw)

    cache_write_raw = _read_attr_or_key(usage_obj, "cache_creation_input_tokens")
    if cache_write_raw is None:
        cache_write_raw = _read_attr_or_key(prompt_details, "cache_write_tokens")
    if cache_write_raw is None:
        cache_write_raw = _read_attr_or_key(prompt_details, "cache_creation_tokens")
    cache_write_opt = _to_optional_int(cache_write_raw)

    cached_known = cached_opt is not None
    cached_tokens = cached_opt if cached_opt is not None else 0
    if not cached_known:
        cache_status = "unknown"
    elif cached_tokens > 0:
        cache_status = "hit"
    else:
        cache_status = "miss"

    return {
        "prompt_tokens": _to_optional_int(_read_attr_or_key(usage_obj, "prompt_tokens")) or 0,
        "completion_tokens": _to_optional_int(_read_attr_or_key(usage_obj, "completion_tokens")) or 0,
        "total_tokens": _to_optional_int(_read_attr_or_key(usage_obj, "total_tokens")) or 0,
        "cached_tokens": cached_tokens,
        "cached_tokens_known": cached_known,
        "cache_status": cache_status,
        "cache_write_tokens": cache_write_opt,
        "reasoning_tokens": _to_optional_int(_read_attr_or_key(completion_details, "reasoning_tokens")) or 0,
        "raw_usage": raw_usage,
    }


def compiled_trace_metadata(
    compiled: Optional[CompiledPrompt],
    *,
    dynamic_chars: int,
    system_chars: int,
    provider: str = "unknown",
    cache_capability_state: str = "unknown",
    rulebook_enabled: bool = True,
    system_prompt_override: bool = False,
) -> Dict[str, Any]:
    """Build safe, non-prose observability metadata for LLM request_started trace events."""
    if compiled is None:
        return {
            "rulebook_enabled": rulebook_enabled,
            "system_prompt_override": system_prompt_override,
            "static_chars": system_chars,
            "dynamic_chars": dynamic_chars,
            "provider": provider,
            "cache_capability_state": cache_capability_state,
        }
    return {
        "rulebook_enabled": rulebook_enabled,
        "system_prompt_override": system_prompt_override,
        "rulebook_version": compiled.rulebook_version,
        "rulebook_hash": compiled.rulebook_hash,
        "pack_ids": list(compiled.pack_ids),
        "skill_ids": list(compiled.skill_ids),
        "static_chars": compiled.static_chars,
        "dynamic_chars": dynamic_chars,
        "tool_schema_hash": compiled.tool_schema_hash,
        "cache_prefix_key": compiled.cache_prefix_key,
        "provider": provider,
        "cache_capability_state": cache_capability_state,
    }
