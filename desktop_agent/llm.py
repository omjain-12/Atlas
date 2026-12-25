import os
import json
import base64
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from enum import Enum
from pydantic import BaseModel, Field, ValidationError
from openai import OpenAI
from dotenv import load_dotenv
from agent.rulebook import (
    build_provider_cache_request_options,
    compiled_trace_metadata,
    extract_usage_telemetry,
    is_cache_parameter_rejection,
    resolve_provider_capabilities,
    strip_cache_options,
)
from capabilities.cancellation import RunCancelledError, raise_if_cancelled, wait_future_cancellable
from capabilities.runtime_flags import flag_enabled
from .models import ToolCall, ExecutionError, ErrorType
from .tracer import record_event
from .prompts import SYSTEM_PROMPT, get_desktop_system_prompt

_INITIAL_SYSTEM_PROMPT = SYSTEM_PROMPT
_ACTIVE_SKILLS: ContextVar[Tuple[str, ...]] = ContextVar(
    "desktop_active_skills", default=()
)


load_dotenv()


DEFAULT_MAX_TOKENS = 4096
DEFAULT_CODE_MAX_TOKENS = 12288


def get_max_tokens() -> int:
    try:
        return max(int(os.environ.get("DESKTOP_LLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS))), 256)
    except ValueError:
        return DEFAULT_MAX_TOKENS


def get_code_max_tokens() -> int:
    base = get_max_tokens()
    try:
        configured = int(os.environ.get("DESKTOP_LLM_CODE_MAX_TOKENS", str(DEFAULT_CODE_MAX_TOKENS)))
        return max(configured, base)
    except ValueError:
        return max(DEFAULT_CODE_MAX_TOKENS, base)


class LLMResponseType(str, Enum):
    TOOL_CALL = "TOOL_CALL"
    TOOL_SEQUENCE = "TOOL_SEQUENCE"
    MILESTONE_SATISFIED = "MILESTONE_SATISFIED"
    MILESTONE_NOT_SATISFIED = "MILESTONE_NOT_SATISFIED"
    TASK_COMPLETE = "TASK_COMPLETE"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    PARSE_ERROR = "PARSE_ERROR"


class LLMResponse(BaseModel):
    action_ids: List[str] = Field(default_factory=list)
    observation_ids: List[str] = Field(default_factory=list)
    type: LLMResponseType
    raw: Optional[str] = None
    tool_call: Optional[ToolCall] = None
    tool_calls: List[ToolCall] = Field(default_factory=list)
    intent: Optional[str] = None
    evidence: Optional[str] = None
    answer: Optional[str] = None
    reason: Optional[str] = None
    finish_reason: Optional[str] = None
    truncated: bool = False


class LLMEngine:
    _client: Optional[OpenAI] = None

    @classmethod
    def get_active_skills(cls) -> Tuple[str, ...]:
        return _ACTIVE_SKILLS.get()

    @classmethod
    @contextmanager
    def bind_active_skills(cls, skill_ids: Tuple[str, ...]) -> Iterator[None]:
        token = _ACTIVE_SKILLS.set(tuple(skill_ids or ()))
        try:
            yield
        finally:
            _ACTIVE_SKILLS.reset(token)

    @classmethod
    def get_client(cls) -> OpenAI:
        if cls._client is None:
            cls._client = OpenAI(
                api_key=os.environ.get("API_KEY"),
                base_url=os.environ.get("BASE_URL"),
            )
        return cls._client

    @classmethod
    def decide(
        cls,
        context: str,
        image_path: Optional[str] = None,
        timeout: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        try:
            call_func = getattr(cls.call, "__func__", cls.call)
            if call_func is _DEFAULT_CALL_FUNC:
                raw, finish_reason = cls._call_with_meta(
                    context,
                    image_path=image_path,
                    timeout=timeout,
                    max_tokens=max_tokens,
                )
            else:
                finish_reason = None
                if image_path:
                    raw = cls.call(context, image_path, timeout=timeout) if timeout else cls.call(context, image_path)
                else:
                    raw = cls.call(context, timeout=timeout) if timeout else cls.call(context)
            response = cls.parse_response(raw, finish_reason=finish_reason)
            record_event(
                "LLM",
                "decision_parsed",
                response_type=response.type,
                intent=response.intent,
                tool_call=response.tool_call,
                evidence=response.evidence,
                reason=response.reason,
                finish_reason=response.finish_reason,
                truncated=response.truncated,
            )
            return response
        except Exception as e:
            record_event(
                "LLM",
                "decision_failed",
                error_type=type(e).__name__,
                error=str(e),
            )
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=str(e), reason=str(e))

    @staticmethod
    def _looks_truncated_json(raw: str, error: Exception) -> bool:
        if not isinstance(error, json.JSONDecodeError):
            return False
        msg = (error.msg or "").lower()
        stripped = (raw or "").rstrip()
        if not stripped:
            return False
        if "unterminated string" in msg:
            return True
        if error.pos >= max(0, len(stripped) - 8) and (
            "expecting" in msg or "unterminated" in msg or "end of" in msg
        ):
            return True
        return False

    @staticmethod
    def _is_max_tokens_error(error: Exception) -> bool:
        msg = str(error).lower()
        mentions_cap = any(
            token in msg for token in ("max_tokens", "max_completion_tokens", "output tokens")
        )
        mentions_limit = any(
            token in msg for token in ("range", "limit", "exceed", "maximum", "invalid", "too large")
        )
        return mentions_cap and mentions_limit

    @classmethod
    def parse_response(cls, raw: str, finish_reason: Optional[str] = None) -> LLMResponse:
        truncated_by_api = finish_reason == "length"
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Response must be a JSON object")
            evidence = data.get("evidence")
            if isinstance(evidence, list) and all(isinstance(item, str) for item in evidence):
                data["evidence"] = "\n".join(item.strip() for item in evidence if item.strip())
            elif evidence is not None and not isinstance(evidence, str):
                raise ValueError("evidence must be a string or a list of strings")
            if "tool_call" in data:
                return LLMResponse(
                    type=LLMResponseType.TOOL_CALL,
                    tool_call=ToolCall(**data["tool_call"]),
                    intent=data.get("intent", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            elif "tool_calls" in data:
                if not isinstance(data["tool_calls"], list) or not data["tool_calls"]:
                    raise ValueError("tool_calls must be a non-empty list")
                if len(data["tool_calls"]) > 4:
                    raise ValueError("tool_calls may contain at most four actions")
                return LLMResponse(
                    type=LLMResponseType.TOOL_SEQUENCE,
                    tool_calls=[ToolCall(**call) for call in data["tool_calls"]],
                    intent=data.get("intent", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            elif data.get("milestone_satisfied") is True:
                return LLMResponse(
                    type=LLMResponseType.MILESTONE_SATISFIED,
                    evidence=data.get("evidence", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            elif "milestone_satisfied" in data:
                return LLMResponse(
                    type=LLMResponseType.MILESTONE_NOT_SATISFIED,
                    raw=raw,
                    evidence=data.get("evidence", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            elif data.get("task_complete") is True:
                return LLMResponse(
                    type=LLMResponseType.TASK_COMPLETE,
                    action_ids=data.get("action_ids", []),
                    observation_ids=data.get("observation_ids", []),
                    answer=data.get("answer", ""),
                    evidence=data.get("evidence", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            elif data.get("needs_human") is True:
                return LLMResponse(
                    type=LLMResponseType.NEEDS_HUMAN,
                    reason=data.get("reason", ""),
                    finish_reason=finish_reason,
                    truncated=truncated_by_api,
                )
            else:
                raise ValueError("Response has no supported decision")
        except (ValueError, TypeError, KeyError) as error:
            reason = str(error)
            if isinstance(error, ValidationError):
                reason = "; ".join(
                    f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                    for item in error.errors()
                )
            is_truncated = truncated_by_api or cls._looks_truncated_json(raw, error)
            return LLMResponse(
                type=LLMResponseType.PARSE_ERROR,
                raw=raw,
                reason=reason,
                finish_reason=finish_reason,
                truncated=is_truncated,
            )

    @staticmethod
    def _extract_usage(response: Any) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        telemetry = extract_usage_telemetry(getattr(response, "usage", None))
        raw_usage = telemetry.pop("raw_usage", None)
        return telemetry, raw_usage

    @classmethod
    def call(
        cls,
        prompt: str,
        image_path: Optional[str] = None,
        timeout: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        raw, _ = cls._call_with_meta(
            prompt,
            image_path=image_path,
            timeout=timeout,
            max_tokens=max_tokens,
        )
        return raw

    @classmethod
    def _call_with_meta(
        cls,
        prompt: str,
        image_path: Optional[str] = None,
        timeout: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        model_name = (
            os.environ.get("DESKTOP_EXECUTION_MODELS")
            or os.environ.get("EXECUTION_MODELS_FULL")
            or "qwen.qwen3-235b-a22b-2507"
        ).split(",")[0].strip()
        if model_name.startswith("openai/"):
            model_name = model_name[7:]
        resolved_max_tokens = (
            max(int(max_tokens), 256) if max_tokens is not None else get_max_tokens()
        )
        content = prompt
        if image_path:
            model_name = os.environ.get("DESKTOP_AGENT_VISION_MODEL", "")
            if not model_name:
                raise ValueError("Set DESKTOP_AGENT_VISION_MODEL to use screenshots")
            encoded = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
            content = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}},
            ]

        if SYSTEM_PROMPT != _INITIAL_SYSTEM_PROMPT:
            sys_content = SYSTEM_PROMPT
            compiled = None
            rb_enabled = flag_enabled("ATLAS_RULEBOOK_ENABLED", True)
            is_override = True
        else:
            sys_content, compiled = get_desktop_system_prompt(skill_ids=cls.get_active_skills())
            rb_enabled = flag_enabled("ATLAS_RULEBOOK_ENABLED", True)
            is_override = False

        base_url = os.environ.get("BASE_URL")
        caps = resolve_provider_capabilities(model_name, base_url, client_kind="openai")
        trace_meta = compiled_trace_metadata(
            compiled,
            dynamic_chars=len(prompt),
            system_chars=len(sys_content),
            provider=caps.provider_name,
            cache_capability_state=caps.capability_state,
            rulebook_enabled=rb_enabled,
            system_prompt_override=is_override,
        )
        plain_messages = [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": content},
        ]
        cache_kwargs, cache_messages, cache_applied = build_provider_cache_request_options(
            capabilities=caps,
            compiled=compiled,
            agent_role="desktop",
            phase="execution",
            model=model_name,
            messages=plain_messages,
        )

        started = time.monotonic()
        record_event(
            "LLM", "request_started",
            agent="desktop",
            llm_phase="execution",
            model=model_name, system_prompt=sys_content,
            prompt=prompt, image_path=image_path,
            max_tokens=resolved_max_tokens,
            system_chars=len(sys_content),
            prompt_chars=len(prompt),
            total_prompt_chars=len(sys_content) + len(prompt),
            cache_key_applied=cache_applied,
            **trace_meta,
        )
        try:
            request: Dict[str, Any] = {
                "model": model_name,
                "messages": cache_messages,
                "temperature": 0.0,
                "max_tokens": resolved_max_tokens,
                "response_format": {"type": "json_object"},
                **cache_kwargs,
            }
            if timeout:
                request["timeout"] = timeout
            def _invoke(req_kwargs: Dict[str, Any]):
                raise_if_cancelled()
                executor = ThreadPoolExecutor(max_workers=1)
                future = executor.submit(cls.get_client().chat.completions.create, **req_kwargs)
                try:
                    return wait_future_cancellable(future, timeout=timeout)
                except FuturesTimeoutError as exc:
                    raise TimeoutError(f"DesktopAgent LLM call to {model_name} exceeded {timeout}s.") from exc
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)
            for _ in range(3):
                try:
                    response = _invoke(request)
                    break
                except RunCancelledError:
                    raise
                except Exception as req_error:
                    if cache_applied and is_cache_parameter_rejection(req_error):
                        record_event(
                            "LLM",
                            "cache_param_fallback",
                            agent="desktop",
                            llm_phase="execution",
                            model=model_name,
                            provider=caps.provider_name,
                            error_type=type(req_error).__name__,
                            error=str(req_error),
                        )
                        request = strip_cache_options(request, plain_messages)
                        cache_applied = False
                        continue
                    if cls._is_max_tokens_error(req_error) and resolved_max_tokens > DEFAULT_MAX_TOKENS:
                        fallback_tokens = 8192 if resolved_max_tokens > 8192 else DEFAULT_MAX_TOKENS
                        record_event(
                            "LLM",
                            "max_tokens_fallback",
                            model=model_name,
                            requested_max_tokens=resolved_max_tokens,
                            fallback_max_tokens=fallback_tokens,
                            error=str(req_error),
                        )
                        request["max_tokens"] = fallback_tokens
                        resolved_max_tokens = fallback_tokens
                        continue
                    raise
            choice = response.choices[0]
            raw = choice.message.content
            finish_reason = getattr(choice, "finish_reason", None)
            reasoning_content = getattr(choice.message, "reasoning_content", None) or ""
            usage, raw_usage = cls._extract_usage(response)
            record_event(
                "LLM",
                "response_received",
                agent="desktop",
                llm_phase="execution",
                model=model_name,
                response_model=getattr(response, "model", None),
                response_id=getattr(response, "id", None),
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                max_tokens=resolved_max_tokens,
                finish_reason=finish_reason,
                usage=usage,
                raw_usage=raw_usage,
                raw=raw,
                raw_chars=len(raw) if isinstance(raw, str) else 0,
                reasoning_content=reasoning_content or None,
                reasoning_chars=len(reasoning_content),
                rulebook_version=(compiled.rulebook_version if compiled else None),
                rulebook_hash=(compiled.rulebook_hash if compiled else None),
            )
            return raw, finish_reason
        except RunCancelledError:
            raise
        except Exception as error:
            record_event(
                "LLM",
                "response_failed",
                agent="desktop",
                llm_phase="execution",
                model=model_name,
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                error_type=type(error).__name__,
                error=str(error),
                rulebook_version=(compiled.rulebook_version if compiled else None),
                rulebook_hash=(compiled.rulebook_hash if compiled else None),
            )
            raise


_DEFAULT_CALL_FUNC = LLMEngine.call.__func__
