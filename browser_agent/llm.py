import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union

import litellm
from dotenv import load_dotenv
from loguru import logger
from pydantic import BaseModel, Field

from .models import AgentOutput, ToolCall


def _trace_mod():
    try:
        from . import trace_viewer

        return trace_viewer
    except ImportError:
        return None


def _record_event(*args, **kwargs):
    mod = _trace_mod()
    if mod is not None:
        mod.record_event(*args, **kwargs)


load_dotenv()


DEFAULT_MAX_TOKENS = 8192
DEFAULT_TIMEOUT_SECONDS = 60.0


def _default_max_tokens() -> int:
    raw = os.environ.get("BROWSER_LLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)).strip()
    try:
        return max(int(raw), 256)
    except ValueError:
        return DEFAULT_MAX_TOKENS


def _default_timeout_seconds() -> float:
    raw = os.environ.get(
        "BROWSER_LLM_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)
    ).strip()
    try:
        return max(float(raw), 5.0)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


class LLMResponseType(str, Enum):
    ACTIONS = "ACTIONS"
    DONE = "DONE"
    NEEDS_REPLANNING = "NEEDS_REPLANNING"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    PARSE_ERROR = "PARSE_ERROR"


class LLMResponse(BaseModel):
    type: LLMResponseType
    output: AgentOutput = Field(default_factory=AgentOutput)
    raw: Optional[str] = None
    parse_error: Optional[str] = None
    truncated: bool = False

    @property
    def tool_calls(self) -> List[ToolCall]:
        return self.output.actions

    @property
    def intent(self) -> str:
        return self.output.next_goal or self.output.evaluation

    @property
    def evidence(self) -> str:
        return self.output.evidence

    @property
    def reason(self) -> str:
        return self.output.replan_reason or self.output.human_reason

    def is_tool_call(self) -> bool:
        return bool(self.output.actions)

    def is_milestone_satisfied(self) -> bool:
        return self.output.done

    def needs_replanning(self) -> bool:
        return self.output.replan


class LLMEngine:
    @classmethod
    def decide(
        cls,
        messages: Union[str, List[Dict[str, str]]],
        model_name: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        try:
            raw, finish_reason = cls._call_with_meta(
                messages, model_name=model_name, max_tokens=max_tokens
            )
            parsed = cls.parse_response(raw, finish_reason=finish_reason)
            if parsed.type == LLMResponseType.PARSE_ERROR:
                logger.error("Unable to parse LLM response: {}", raw)
            return parsed
        except Exception as exc:
            logger.exception("LLM decision failed: {}", exc)
            _record_event(
                "LLM",
                "decision_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return LLMResponse(
                type=LLMResponseType.PARSE_ERROR,
                raw=str(exc),
                parse_error=str(exc),
                truncated=False,
            )

    @staticmethod
    def _strip_code_fence(raw: str) -> str:
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
        return cleaned.strip()

    @classmethod
    def _looks_truncated_json(cls, raw: str, exc: json.JSONDecodeError) -> bool:
        cleaned = cls._strip_code_fence(raw)
        if not cleaned.startswith("{"):
            return False
        msg = exc.msg.lower()
        if "unterminated string" in msg:
            return True
        return not cleaned.endswith("}") and exc.pos >= max(len(cleaned) - 2, 0)

    @staticmethod
    def _extract_action_arguments(action: Dict[str, Any]) -> Dict[str, Any]:
        for key in ("arguments", "parameters"):
            if key in action and action[key] is not None:
                val = action[key]
                if isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except json.JSONDecodeError:
                        val = {}
                if isinstance(val, dict) and val:
                    return dict(val)
                if isinstance(val, dict):
                    break
        reserved = {
            "tool_name",
            "name",
            "arguments",
            "parameters",
            "call_id",
            "id",
            "type",
        }
        return {k: v for k, v in action.items() if k not in reserved}

    @classmethod
    def parse_response(
        cls, raw: str, finish_reason: Optional[str] = None
    ) -> LLMResponse:
        truncated_by_api = finish_reason == "length"
        try:
            data = cls._load_json(raw)
            actions = data.get("actions", data.get("tool_calls", []))
            if isinstance(data.get("tool_call"), dict):
                actions = [data["tool_call"]]

            parsed_actions = [
                ToolCall(
                    tool_name=action.get("tool_name", action.get("name", "")),
                    arguments=cls._extract_action_arguments(action),
                )
                for action in actions
                if isinstance(action, dict)
            ]

            plan = data.get("plan", [])
            if isinstance(plan, list):
                plan = [
                    item.get("description", "") if isinstance(item, dict) else str(item)
                    for item in plan
                ]
            else:
                plan = []

            output = AgentOutput(
                evaluation=str(data.get("evaluation", data.get("intent", ""))),
                memory=str(data.get("memory", "")),
                next_goal=str(data.get("next_goal", "")),
                plan=[item for item in plan if item],
                actions=parsed_actions,
                done=bool(data.get("done", data.get("milestone_satisfied", False))),
                evidence=str(data.get("evidence", "")),
                needs_human=bool(data.get("needs_human", False)),
                human_reason=str(data.get("human_reason", data.get("reason", ""))),
                replan=bool(data.get("replan", data.get("needs_replanning", False))),
                replan_reason=str(data.get("replan_reason", data.get("reason", ""))),
            )

            parse_error: Optional[str] = None
            if output.needs_human:
                response_type = LLMResponseType.NEEDS_HUMAN
            elif output.replan:
                response_type = LLMResponseType.NEEDS_REPLANNING
            elif output.done:
                response_type = LLMResponseType.DONE
            elif output.actions:
                response_type = LLMResponseType.ACTIONS
            else:
                response_type = LLMResponseType.PARSE_ERROR
                parse_error = "No executable action was returned."

            return LLMResponse(
                type=response_type,
                output=output,
                raw=raw,
                parse_error=parse_error,
                truncated=truncated_by_api,
            )
        except json.JSONDecodeError as exc:
            is_truncated = truncated_by_api or cls._looks_truncated_json(raw, exc)
            logger.error("Response parsing failed: {}", exc)
            return LLMResponse(
                type=LLMResponseType.PARSE_ERROR,
                raw=raw,
                parse_error=str(exc),
                truncated=is_truncated,
            )
        except Exception as exc:
            logger.error("Response parsing failed: {}", exc)
            return LLMResponse(
                type=LLMResponseType.PARSE_ERROR,
                raw=raw,
                parse_error=str(exc),
                truncated=truncated_by_api,
            )

    @classmethod
    def _load_json(cls, raw: str) -> Dict[str, Any]:
        return json.loads(cls._strip_code_fence(raw))

    @classmethod
    def call(
        cls,
        messages: Union[str, List[Dict[str, str]]],
        model_name: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        content, _ = cls._call_with_meta(
            messages, model_name=model_name, max_tokens=max_tokens
        )
        return content

    @classmethod
    def _call_with_meta(
        cls,
        messages: Union[str, List[Dict[str, str]]],
        model_name: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> Tuple[str, Optional[str]]:
        model_name = model_name or os.environ.get(
            "EXECUTION_MODELS_FULL", "openai/qwen.qwen3-235b-a22b-2507"
        )
        models = [name.strip() for name in model_name.split(",") if name.strip()]
        if not models:
            raise ValueError("No LLM models were configured.")

        request_messages = (
            [{"role": "user", "content": messages}]
            if isinstance(messages, str)
            else messages
        )
        mod = _trace_mod()
        if mod is not None:
            clean_messages, attached_images = mod.sanitize_messages_for_trace(
                request_messages
            )
        else:
            clean_messages, attached_images = request_messages, []
        resolved_max_tokens = (
            max_tokens if max_tokens is not None else _default_max_tokens()
        )
        request_timeout = _default_timeout_seconds()
        hard_timeout = request_timeout + 15.0
        last_error: Optional[Exception] = None

        for model in models:
            for attempt in range(3):
                started = time.monotonic()
                try:
                    kwargs: Dict[str, Any] = {
                        "model": model,
                        "messages": request_messages,
                        "temperature": 0.0,
                        "max_tokens": resolved_max_tokens,
                        "response_format": {"type": "json_object"},
                        "stream": False,
                        "timeout": request_timeout,
                        "num_retries": 0,
                    }
                    if os.environ.get("BASE_URL"):
                        kwargs["api_base"] = os.environ["BASE_URL"]
                    if os.environ.get("API_KEY"):
                        kwargs["api_key"] = os.environ["API_KEY"]

                    _record_event(
                        "LLM",
                        "request_started",
                        model=model,
                        attempt=attempt + 1,
                        messages=clean_messages,
                        attached_images=attached_images,
                        temperature=kwargs["temperature"],
                        max_tokens=kwargs["max_tokens"],
                    )
                    logger.debug(
                        "Calling browser model={} attempt={} messages={}",
                        model,
                        attempt + 1,
                        len(request_messages),
                    )
                    executor = ThreadPoolExecutor(max_workers=1)
                    future = executor.submit(litellm.completion, **kwargs)
                    try:
                        response = future.result(timeout=hard_timeout)
                    except FuturesTimeoutError as exc:
                        raise TimeoutError(
                            f"LLM call to {model} exceeded {hard_timeout:g}s wall-clock deadline."
                        ) from exc
                    finally:
                        executor.shutdown(wait=False, cancel_futures=True)
                    choice = response.choices[0]
                    content = choice.message.content or ""
                    finish_reason = getattr(choice, "finish_reason", None)
                    _record_event(
                        "LLM",
                        "response_received",
                        model=model,
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        finish_reason=finish_reason,
                        raw=content or "{}",
                    )
                    return (content or "{}"), finish_reason
                except Exception as exc:
                    last_error = exc
                    _record_event(
                        "LLM",
                        "response_failed",
                        model=model,
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    if isinstance(
                        exc, (litellm.BadRequestError, litellm.AuthenticationError)
                    ):
                        break
                    if attempt < 2:
                        delay = 1.0 * (2**attempt) + random.uniform(0, 0.5)
                        logger.warning(
                            "Model {} failed; retrying in {:.2f}s: {}",
                            model,
                            delay,
                            exc,
                        )
                        time.sleep(delay)
                    else:
                        logger.warning("Model {} exhausted retries: {}", model, exc)

        raise last_error or RuntimeError("All configured browser models failed.")
