"""Conservative provider capability detection and prompt-cache key policy for Atlas."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict

from capabilities.runtime_flags import flag_enabled

from .models import CompiledPrompt

_CACHE_PARAM_ERROR_MARKERS = (
    "prompt_cache_key",
    "cache_control",
    "extra inputs are not permitted",
    "unrecognized request argument",
    "unknown field",
    "unexpected keyword",
    "unsupported parameter",
)


class ProviderCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str
    automatic_prefix_caching: Optional[bool] = None
    explicit_cache_breakpoint: bool = False
    prompt_cache_key_supported: bool = False
    cache_ttl_supported: bool = False
    cached_tokens_usage_fields: Tuple[str, ...] = (
        "prompt_tokens_details.cached_tokens",
        "cache_read_input_tokens",
        "cached_content_token_count",
    )
    capability_state: str = "unknown"


def _normalized_host(base_url: Optional[str]) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    try:
        return (urlparse(raw).hostname or "").lower()
    except Exception:
        return ""


def model_family(model_name: str) -> str:
    clean = str(model_name or "").strip().lower()
    if "/" in clean:
        clean = clean.split("/", 1)[1]
    clean = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", clean)
    clean = re.sub(r"[^a-z0-9._-]+", "-", clean).strip("-")
    return clean[:40] or "unknown"


def resolve_provider_capabilities(
    model: str,
    base_url: Optional[str] = None,
    *,
    client_kind: str = "openai",
) -> ProviderCapabilities:
    """Resolve provider prompt-cache capabilities conservatively without guessing parameters."""
    host = _normalized_host(base_url)
    lower_model = str(model or "").strip().lower()
    short_model = lower_model.split("/", 1)[1] if "/" in lower_model else lower_model

    if host and host not in {
        "api.openai.com",
        "api.anthropic.com",
        "generativelanguage.googleapis.com",
    }:
        return ProviderCapabilities(
            provider_name="openai_compatible",
            automatic_prefix_caching=None,
            explicit_cache_breakpoint=False,
            prompt_cache_key_supported=False,
            cache_ttl_supported=False,
            capability_state="unknown",
        )

    if (not host or host == "api.openai.com") and short_model.startswith(
        ("gpt-", "o1", "o3", "o4", "chatgpt-")
    ):
        return ProviderCapabilities(
            provider_name="openai",
            automatic_prefix_caching=True,
            explicit_cache_breakpoint=False,
            prompt_cache_key_supported=True,
            cache_ttl_supported=False,
            capability_state="supported",
        )

    if (
        client_kind == "litellm"
        and (lower_model.startswith("anthropic/") or "claude" in short_model)
        and (not host or host == "api.anthropic.com")
    ):
        return ProviderCapabilities(
            provider_name="anthropic",
            automatic_prefix_caching=False,
            explicit_cache_breakpoint=True,
            prompt_cache_key_supported=False,
            cache_ttl_supported=False,
            capability_state="supported",
        )

    if (
        lower_model.startswith(("gemini/", "google/")) or "gemini" in short_model
    ) and (not host or host == "generativelanguage.googleapis.com"):
        return ProviderCapabilities(
            provider_name="gemini",
            automatic_prefix_caching=True,
            explicit_cache_breakpoint=False,
            prompt_cache_key_supported=False,
            cache_ttl_supported=False,
            capability_state="automatic_only",
        )

    return ProviderCapabilities(
        provider_name="unknown" if not host else "openai_compatible",
        automatic_prefix_caching=None,
        explicit_cache_breakpoint=False,
        prompt_cache_key_supported=False,
        cache_ttl_supported=False,
        capability_state="unknown",
    )


def build_explicit_cache_key(
    *,
    agent_role: str,
    phase: str,
    model: str,
    compiled: CompiledPrompt,
    workspace_id: Optional[str] = None,
) -> str:
    """Build a deterministic isolation-safe cache key excluding any user/task data."""
    import os

    resolved_ws = (
        workspace_id
        or os.environ.get("ATLAS_WORKSPACE_ID")
        or os.environ.get("ATLAS_TENANT_ID")
        or "default"
    )
    fam = model_family(model)
    scope_digest = hashlib.sha256(
        "|".join(
            [
                str(agent_role),
                str(phase),
                fam,
                str(compiled.rulebook_version),
                str(compiled.rulebook_hash),
                str(compiled.tool_schema_hash),
                ",".join(compiled.skill_ids),
                str(resolved_ws),
            ]
        ).encode("utf-8")
    ).hexdigest()[:24]
    raw = f"atlas:{str(agent_role)[:7]}:{str(phase)[:5]}:{fam[:12]}:{scope_digest}"
    return raw[:64]


def build_provider_cache_request_options(
    *,
    capabilities: ProviderCapabilities,
    compiled: Optional[CompiledPrompt],
    agent_role: str,
    phase: str,
    model: str,
    messages: List[Dict[str, Any]],
    workspace_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
    """Return optional provider cache kwargs and (possibly annotated) messages cleanly.

    Unknown providers and disabled cache flags receive the plain stable prefix only.
    """
    if compiled is None or not flag_enabled("ATLAS_PROMPT_CACHE_ENABLED", True):
        return {}, messages, False

    extra_kwargs: Dict[str, Any] = {}
    out_messages = messages
    applied = False

    if (
        capabilities.prompt_cache_key_supported
        and flag_enabled("ATLAS_PROMPT_CACHE_EXPLICIT_KEY_ENABLED", True)
    ):
        extra_kwargs["prompt_cache_key"] = build_explicit_cache_key(
            agent_role=agent_role,
            phase=phase,
            model=model,
            compiled=compiled,
            workspace_id=workspace_id,
        )
        applied = True

    if (
        capabilities.explicit_cache_breakpoint
        and flag_enabled("ATLAS_PROMPT_CACHE_BREAKPOINTS_ENABLED", False)
        and out_messages
        and out_messages[0].get("role") == "system"
        and isinstance(out_messages[0].get("content"), str)
    ):
        out_messages = [dict(m) for m in out_messages]
        out_messages[0]["content"] = [
            {
                "type": "text",
                "text": out_messages[0]["content"],
                "cache_control": {"type": "ephemeral"},
            }
        ]
        applied = True

    return extra_kwargs, out_messages, applied


def is_cache_parameter_rejection(exc: Exception) -> bool:
    """Detect provider 400/BadRequest rejections caused by optional cache fields."""
    msg = str(exc or "").lower()
    return any(marker in msg for marker in _CACHE_PARAM_ERROR_MARKERS)


def strip_cache_options(
    request_kwargs: Dict[str, Any],
    plain_messages: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Return a clean copy of request kwargs without optional provider cache controls."""
    cleaned = dict(request_kwargs)
    cleaned.pop("prompt_cache_key", None)
    cleaned["messages"] = plain_messages
    return cleaned
