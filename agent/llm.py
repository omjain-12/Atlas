from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from enum import Enum
import inspect
import json
import os
import random
import threading
import time
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from openai import APIConnectionError, APITimeoutError, AuthenticationError, BadRequestError, OpenAI
from pydantic import BaseModel, Field

from capabilities.budget import clamp_timeout, remaining_seconds
from capabilities.cancellation import RunCancelledError, raise_if_cancelled, wait_future_cancellable
from capabilities.runtime_flags import flag_enabled

from .rulebook import (
    AgentScope,
    CompiledPrompt,
    RulebookError,
    RulePhase,
    build_provider_cache_request_options,
    compile_prompt,
    compiled_trace_metadata,
    extract_usage_telemetry,
    is_cache_parameter_rejection,
    resolve_provider_capabilities,
    strip_cache_options,
)
from .tracer import record_event

load_dotenv()

DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_TOKENS = 4096

DEFAULT_SYSTEM_PROMPT = (
    "You are Atlas MainAgent, the central orchestrator coordinating a BrowserAgent "
    "and a DesktopAgent on Windows. Always return a single strictly valid JSON object "
    "matching the requested schema with no markdown wrapping or extra commentary."
)


class MainLLMResponseType(str, Enum):
    PLAN = "PLAN"
    EVALUATION = "EVALUATION"
    TASK_INTERPRETATION = "TASK_INTERPRETATION"
    HUMAN_INTERPRETATION = "HUMAN_INTERPRETATION"
    VERIFICATION = "VERIFICATION"
    COMPRESSION = "COMPRESSION"
    SYNTHESIS = "SYNTHESIS"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    PARSE_ERROR = "PARSE_ERROR"


_REQUIRED_KEYS: Dict[MainLLMResponseType, tuple[str, ...]] = {
    MainLLMResponseType.PLAN: (),
    MainLLMResponseType.EVALUATION: ("step_succeeded",),
    MainLLMResponseType.TASK_INTERPRETATION: ("intent",),
    MainLLMResponseType.HUMAN_INTERPRETATION: ("action",),
    MainLLMResponseType.VERIFICATION: ("objective_achieved",),
    MainLLMResponseType.COMPRESSION: ("summary",),
    MainLLMResponseType.SYNTHESIS: ("content",),
}


class MainLLMResponse(BaseModel):
    type: MainLLMResponseType
    raw: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None
    model: Optional[str] = None
    usage: Dict[str, Any] = Field(default_factory=dict)

    def is_error(self) -> bool:
        return self.type == MainLLMResponseType.PARSE_ERROR


_RESPONSE_PHASE_MAP: Dict[MainLLMResponseType, RulePhase] = {
    MainLLMResponseType.PLAN: RulePhase.PLANNING,
    MainLLMResponseType.EVALUATION: RulePhase.EVALUATION,
    MainLLMResponseType.VERIFICATION: RulePhase.VERIFICATION,
    MainLLMResponseType.SYNTHESIS: RulePhase.SYNTHESIS,
    MainLLMResponseType.TASK_INTERPRETATION: RulePhase.TASK_INTERPRETATION,
    MainLLMResponseType.HUMAN_INTERPRETATION: RulePhase.HUMAN_INTERPRETATION,
    MainLLMResponseType.COMPRESSION: RulePhase.COMPRESSION,
}


class MainLLMEngine:
    _client: Optional[OpenAI] = None
    _client_config: Optional[tuple[Optional[str], Optional[str]]] = None
    _thread_state = threading.local()

    @classmethod
    def get_client(cls) -> OpenAI:
        api_key = os.environ.get("API_KEY")
        base_url = os.environ.get("BASE_URL")
        if not api_key:
            raise ValueError("API_KEY is not configured in environment or .env.")
        config = (api_key, base_url)
        if cls._client is None or cls._client_config != config:
            cls._client = OpenAI(api_key=api_key, base_url=base_url, max_retries=0)
            cls._client_config = config
        return cls._client

    @classmethod
    def _model_candidates(cls, role: str) -> List[str]:
        if role in {"planning", "verification"}:
            raw_list = (
                os.environ.get("MAIN_PLANNING_MODELS")
                or os.environ.get("PLANNING_MODELS")
                or os.environ.get("EXECUTION_MODELS_FULL")
                or "qwen.qwen3-235b-a22b-2507"
            )
        else:
            raw_list = (
                os.environ.get("MAIN_EXECUTION_MODELS")
                or os.environ.get("EXECUTION_MODELS_FULL")
                or os.environ.get("EXECUTION_MODELS_FAST")
                or "qwen.qwen3-235b-a22b-2507"
            )
        models: List[str] = []
        for entry in raw_list.split(","):
            name = entry.strip()
            if name.startswith("openai/"):
                name = name[7:]
            if name and name not in models:
                models.append(name)
        return models

    @classmethod
    def _timeout_seconds(cls) -> float:
        try:
            return max(float(os.environ.get("MAIN_LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)), 5.0)
        except ValueError:
            return DEFAULT_TIMEOUT_SECONDS

    @classmethod
    def _max_tokens(cls) -> int:
        try:
            return max(int(os.environ.get("MAIN_LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS)), 256)
        except ValueError:
            return DEFAULT_MAX_TOKENS

    @classmethod
    def _resolve_system_prompt(
        cls,
        *,
        response_type: Optional[MainLLMResponseType] = None,
        role: str = "execution",
        system_prompt: Optional[str] = None,
    ) -> tuple[str, Optional[CompiledPrompt], str, bool, bool]:
        if response_type is not None and response_type in _RESPONSE_PHASE_MAP:
            phase = _RESPONSE_PHASE_MAP[response_type]
        elif role == "planning":
            phase = RulePhase.PLANNING
        elif role == "verification":
            phase = RulePhase.VERIFICATION
        else:
            phase = RulePhase.EXECUTION

        rb_enabled = flag_enabled("ATLAS_RULEBOOK_ENABLED", True)
        if system_prompt is not None:
            return system_prompt, None, phase.value, rb_enabled, True
        if not rb_enabled:
            return DEFAULT_SYSTEM_PROMPT, None, phase.value, False, False

        compiled = compile_prompt(AgentScope.MAIN, phase)
        return compiled.system_text, compiled, phase.value, True, False

    @classmethod
    def decide(
        cls,
        prompt: str,
        response_type: MainLLMResponseType,
        role: Optional[str] = None,
        system_prompt: Optional[str] = None,
        token_usage: Optional[Any] = None,
    ) -> MainLLMResponse:
        resolved_role = role or (
            "planning"
            if response_type in {MainLLMResponseType.PLAN, MainLLMResponseType.VERIFICATION}
            else "execution"
        )
        try:
            sys_content, compiled, phase_str, _, is_override = cls._resolve_system_prompt(
                response_type=response_type,
                role=resolved_role,
                system_prompt=system_prompt,
            )
            prev_compiled = getattr(cls._thread_state, "active_compiled", None)
            prev_phase = getattr(cls._thread_state, "active_phase", None)
            prev_override = getattr(cls._thread_state, "active_override", None)
            cls._thread_state.active_compiled = compiled
            cls._thread_state.active_phase = phase_str
            cls._thread_state.active_override = is_override
            try:
                raw, usage, model = cls._invoke_call(
                    prompt,
                    role=resolved_role,
                    system_prompt=sys_content,
                )
            finally:
                cls._thread_state.active_compiled = prev_compiled
                cls._thread_state.active_phase = prev_phase
                cls._thread_state.active_override = prev_override

            parsed = cls.parse_response(raw, response_type)
            parsed.usage = usage
            parsed.model = model
            if token_usage is not None and usage:
                token_usage.prompt_tokens += usage.get("prompt_tokens", 0)
                token_usage.completion_tokens += usage.get("completion_tokens", 0)
                token_usage.total_tokens += usage.get("total_tokens", 0)
                if hasattr(token_usage, "cached_tokens"):
                    token_usage.cached_tokens += usage.get("cached_tokens", 0)
                if hasattr(token_usage, "cached_tokens_known") and usage.get("cached_tokens_known"):
                    token_usage.cached_tokens_known = True
                if hasattr(token_usage, "cache_write_tokens") and usage.get("cache_write_tokens"):
                    token_usage.cache_write_tokens += int(usage.get("cache_write_tokens") or 0)
            record_event(
                "LLM",
                "decision_parsed",
                response_type=parsed.type,
                llm_phase=phase_str,
                model=model,
                reason=parsed.reason,
                usage=usage,
                rulebook_version=(compiled.rulebook_version if compiled else None),
                rulebook_hash=(compiled.rulebook_hash if compiled else None),
                pack_ids=(list(compiled.pack_ids) if compiled else []),
            )
            return parsed
        except Exception as exc:
            record_event(
                "LLM",
                "decision_failed",
                response_type=response_type,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return MainLLMResponse(
                type=MainLLMResponseType.PARSE_ERROR,
                raw=str(exc),
                reason=str(exc),
            )

    @classmethod
    def _invoke_call(
        cls,
        prompt: str,
        role: str,
        system_prompt: Optional[str],
    ) -> tuple[str, Dict[str, int], Optional[str]]:
        cls._thread_state.last_usage = {}
        cls._thread_state.last_model = None

        call_fn = cls.call
        accepts_role_and_system = False
        try:
            sig = inspect.signature(call_fn)
            params = sig.parameters
            accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            accepts_role_and_system = accepts_kwargs or ("role" in params and "system_prompt" in params)
        except (TypeError, ValueError):
            accepts_role_and_system = False

        if accepts_role_and_system:
            raw = call_fn(prompt, system_prompt=system_prompt, role=role)
        else:
            raw = call_fn(prompt)

        usage = dict(getattr(cls._thread_state, "last_usage", {}) or {})
        model = getattr(cls._thread_state, "last_model", None)
        return raw, usage, model

    @classmethod
    def parse_response(cls, raw: str, expected_type: MainLLMResponseType) -> MainLLMResponse:
        if not isinstance(raw, str) or not raw.strip():
            return MainLLMResponse(
                type=MainLLMResponseType.PARSE_ERROR,
                raw=raw,
                reason="Empty LLM response",
            )
        try:
            data = cls._load_json(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            return MainLLMResponse(
                type=MainLLMResponseType.PARSE_ERROR,
                raw=raw,
                reason=f"Invalid JSON: {exc}",
            )

        if not isinstance(data, dict):
            return MainLLMResponse(
                type=MainLLMResponseType.PARSE_ERROR,
                raw=raw,
                reason="Response JSON must be an object",
            )

        required = _REQUIRED_KEYS.get(expected_type, ())
        missing = [k for k in required if k not in data]
        if missing:
            return MainLLMResponse(
                type=MainLLMResponseType.PARSE_ERROR,
                raw=raw,
                reason=f"Missing required keys: {', '.join(missing)}",
            )

        if expected_type == MainLLMResponseType.PLAN:
            if not data.get("needs_clarification") and not isinstance(data.get("steps"), list):
                return MainLLMResponse(
                    type=MainLLMResponseType.PARSE_ERROR,
                    raw=raw,
                    reason="Plan response must include 'steps' list or 'needs_clarification'",
                )
            if "needs_clarification" in data and type(data["needs_clarification"]) is not bool:
                return MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, raw=raw, reason="needs_clarification must be boolean")
        for key in ("step_succeeded", "needs_replanning", "needs_clarification", "objective_achieved"):
            if key in data and type(data[key]) is not bool:
                return MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, raw=raw, reason=f"{key} must be boolean")
        if expected_type == MainLLMResponseType.HUMAN_INTERPRETATION and str(data.get("action", "")).upper() not in {
            "APPROVE", "DENY", "PROVIDE_INPUT", "MODIFY", "CANCEL", "NEW_TASK", "PROGRESS_QUERY"
        }:
            return MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, raw=raw, reason="Unknown human action")

        return MainLLMResponse(type=expected_type, raw=raw, data=data)

    @staticmethod
    def _load_json(raw: str) -> Any:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                return json.loads(cleaned[start : end + 1])
            raise

    @classmethod
    def call(
        cls,
        prompt: str,
        system_prompt: Optional[str] = None,
        role: str = "execution",
        timeout: Optional[float] = None,
    ) -> str:
        active_compiled = getattr(cls._thread_state, "active_compiled", None)
        active_phase = getattr(cls._thread_state, "active_phase", None)
        active_override = getattr(cls._thread_state, "active_override", None)

        if active_compiled is not None and system_prompt == active_compiled.system_text:
            sys_content = active_compiled.system_text
            compiled = active_compiled
            phase_str = active_phase or role
            rb_enabled = True
            is_override = False
        elif system_prompt is not None and active_override is True:
            sys_content = system_prompt
            compiled = None
            phase_str = active_phase or role
            rb_enabled = flag_enabled("ATLAS_RULEBOOK_ENABLED", True)
            is_override = True
        else:
            sys_content, compiled, phase_str, rb_enabled, is_override = cls._resolve_system_prompt(
                role=role,
                system_prompt=system_prompt,
            )

        client = cls.get_client()
        models = cls._model_candidates(role)
        request_timeout = timeout or cls._timeout_seconds()
        hard_timeout = request_timeout + 15.0
        max_tokens = cls._max_tokens()
        base_url = os.environ.get("BASE_URL")
        plain_messages = [
            {"role": "system", "content": sys_content},
            {"role": "user", "content": prompt},
        ]
        last_error: Optional[Exception] = None

        for model_name in models:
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
            cache_kwargs, cache_messages, cache_applied = build_provider_cache_request_options(
                capabilities=caps,
                compiled=compiled,
                agent_role="main",
                phase=phase_str,
                model=model_name,
                messages=plain_messages,
            )
            for attempt in range(2):
                raise_if_cancelled()
                rem_budget = remaining_seconds()
                if rem_budget is not None and rem_budget <= 1.0:
                    raise TimeoutError("Parent execution budget exhausted before MainAgent LLM call.")
                bounded_timeout = clamp_timeout(request_timeout, minimum_seconds=2.0)
                bounded_hard = bounded_timeout + 5.0 if rem_budget is not None else hard_timeout
                started = time.monotonic()
                record_event(
                    "LLM",
                    "request_started",
                    agent="main",
                    llm_phase=phase_str,
                    role=role,
                    model=model_name,
                    attempt=attempt + 1,
                    system_prompt=sys_content,
                    prompt=prompt,
                    system_chars=len(sys_content),
                    prompt_chars=len(prompt),
                    total_prompt_chars=len(sys_content) + len(prompt),
                    temperature=0.0,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object"},
                    timeout_seconds=bounded_timeout,
                    cache_key_applied=cache_applied,
                    **trace_meta,
                )
                try:
                    request: Dict[str, Any] = {
                        "model": model_name,
                        "messages": cache_messages,
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                        "timeout": bounded_timeout,
                        **cache_kwargs,
                    }

                    def _invoke_main(req_kwargs: Dict[str, Any]):
                        executor = ThreadPoolExecutor(max_workers=1)
                        future = executor.submit(client.chat.completions.create, **req_kwargs)
                        try:
                            return wait_future_cancellable(future, timeout=bounded_hard)
                        except FuturesTimeoutError as exc:
                            raise TimeoutError(
                                f"MainAgent LLM call to {model_name} exceeded {bounded_hard:g}s."
                            ) from exc
                        finally:
                            executor.shutdown(wait=False, cancel_futures=True)

                    try:
                        response = _invoke_main(request)
                    except RunCancelledError:
                        raise
                    except Exception as req_exc:
                        if cache_applied and is_cache_parameter_rejection(req_exc):
                            record_event(
                                "LLM",
                                "cache_param_fallback",
                                agent="main",
                                llm_phase=phase_str,
                                role=role,
                                model=model_name,
                                provider=caps.provider_name,
                                error_type=type(req_exc).__name__,
                                error=str(req_exc),
                            )
                            request = strip_cache_options(request, plain_messages)
                            cache_kwargs = {}
                            cache_messages = plain_messages
                            cache_applied = False
                            response = _invoke_main(request)
                        else:
                            raise

                    choice = response.choices[0]
                    raw = (choice.message.content or "").strip()
                    reasoning_content = getattr(choice.message, "reasoning_content", None) or ""
                    telemetry = extract_usage_telemetry(getattr(response, "usage", None))
                    raw_usage = telemetry.pop("raw_usage", None)
                    usage = telemetry
                    cls._thread_state.last_usage = usage
                    cls._thread_state.last_model = model_name
                    record_event(
                        "LLM",
                        "response_received",
                        agent="main",
                        llm_phase=phase_str,
                        role=role,
                        model=model_name,
                        response_model=getattr(response, "model", None),
                        response_id=getattr(response, "id", None),
                        system_fingerprint=getattr(response, "system_fingerprint", None),
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        finish_reason=getattr(choice, "finish_reason", None),
                        usage=usage,
                        raw_usage=raw_usage,
                        raw=raw,
                        raw_chars=len(raw),
                        reasoning_content=reasoning_content or None,
                        reasoning_chars=len(reasoning_content),
                        rulebook_version=(compiled.rulebook_version if compiled else None),
                        rulebook_hash=(compiled.rulebook_hash if compiled else None),
                    )
                    return raw
                except RunCancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    record_event(
                        "LLM",
                        "response_failed",
                        agent="main",
                        llm_phase=phase_str,
                        role=role,
                        model=model_name,
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        timeout_seconds=request_timeout,
                        system_chars=len(sys_content),
                        prompt_chars=len(prompt),
                        total_prompt_chars=len(sys_content) + len(prompt),
                        error_type=type(exc).__name__,
                        error=str(exc),
                        rulebook_version=(compiled.rulebook_version if compiled else None),
                        rulebook_hash=(compiled.rulebook_hash if compiled else None),
                    )
                    if isinstance(exc, (BadRequestError, AuthenticationError)):
                        break
                    if attempt == 0 and isinstance(exc, (APIConnectionError, APITimeoutError, TimeoutError, Exception)):
                        rem = remaining_seconds()
                        if rem is not None and rem <= 2.0:
                            break
                        delay = 1.0 + random.uniform(0, 0.5)
                        time.sleep(min(delay, rem) if rem is not None else delay)

        raise last_error or RuntimeError("All configured MainAgent LLM models failed.")
