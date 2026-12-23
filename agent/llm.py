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
    usage: Dict[str, int] = Field(default_factory=dict)

    def is_error(self) -> bool:
        return self.type == MainLLMResponseType.PARSE_ERROR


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
            raw, usage, model = cls._invoke_call(
                prompt,
                role=resolved_role,
                system_prompt=system_prompt,
            )
            parsed = cls.parse_response(raw, response_type)
            parsed.usage = usage
            parsed.model = model
            if token_usage is not None and usage:
                token_usage.prompt_tokens += usage.get("prompt_tokens", 0)
                token_usage.completion_tokens += usage.get("completion_tokens", 0)
                token_usage.total_tokens += usage.get("total_tokens", 0)
            record_event(
                "LLM",
                "decision_parsed",
                response_type=parsed.type,
                model=model,
                reason=parsed.reason,
                usage=usage,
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
        client = cls.get_client()
        models = cls._model_candidates(role)
        request_timeout = timeout or cls._timeout_seconds()
        hard_timeout = request_timeout + 15.0
        max_tokens = cls._max_tokens()
        sys_content = system_prompt or DEFAULT_SYSTEM_PROMPT
        last_error: Optional[Exception] = None

        for model_name in models:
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
                )
                try:
                    request = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": sys_content},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0.0,
                        "max_tokens": max_tokens,
                        "response_format": {"type": "json_object"},
                        "timeout": bounded_timeout,
                    }
                    executor = ThreadPoolExecutor(max_workers=1)
                    future = executor.submit(client.chat.completions.create, **request)
                    try:
                        response = wait_future_cancellable(future, timeout=bounded_hard)
                    except FuturesTimeoutError as exc:
                        raise TimeoutError(
                            f"MainAgent LLM call to {model_name} exceeded {bounded_hard:g}s."
                        ) from exc
                    finally:
                        executor.shutdown(wait=False, cancel_futures=True)

                    choice = response.choices[0]
                    raw = (choice.message.content or "").strip()
                    reasoning_content = getattr(choice.message, "reasoning_content", None) or ""
                    usage_obj = getattr(response, "usage", None)
                    prompt_details = getattr(usage_obj, "prompt_tokens_details", None) if usage_obj else None
                    completion_details = getattr(usage_obj, "completion_tokens_details", None) if usage_obj else None
                    raw_usage = None
                    if usage_obj is not None and hasattr(usage_obj, "model_dump"):
                        try:
                            raw_usage = usage_obj.model_dump()
                        except Exception:
                            raw_usage = None
                    usage = {
                        "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
                        "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
                        "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
                        "cached_tokens": int(getattr(prompt_details, "cached_tokens", 0) or 0),
                        "reasoning_tokens": int(getattr(completion_details, "reasoning_tokens", 0) or 0),
                    }
                    cls._thread_state.last_usage = usage
                    cls._thread_state.last_model = model_name
                    record_event(
                        "LLM",
                        "response_received",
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
                    )
                    return raw
                except RunCancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    record_event(
                        "LLM",
                        "response_failed",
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
