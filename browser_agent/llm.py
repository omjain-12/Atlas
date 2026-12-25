import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union

import litellm
from dotenv import load_dotenv
from loguru import logger
from pydantic import BaseModel, Field

from agent.rulebook import (
    CompiledPrompt,
    build_provider_cache_request_options,
    compiled_trace_metadata,
    extract_usage_telemetry,
    is_cache_parameter_rejection,
    resolve_provider_capabilities,
    strip_cache_options,
)
from capabilities.budget import clamp_timeout, remaining_seconds
from capabilities.cancellation import RunCancelledError, raise_if_cancelled, wait_future_cancellable
from capabilities.runtime_flags import flag_enabled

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
    _thread_state = threading.local()

    @classmethod
    def set_pending_compiled(
        cls,
        compiled: Optional[CompiledPrompt],
        *,
        llm_phase: str = "execution",
    ) -> None:
        cls._thread_state.pending_compiled = compiled
        cls._thread_state.pending_phase = llm_phase

    @classmethod
    def _consume_pending_compiled(cls) -> tuple[Optional[CompiledPrompt], str]:
        compiled = getattr(cls._thread_state, "pending_compiled", None)
        llm_phase = getattr(cls._thread_state, "pending_phase", None) or "execution"
        cls._thread_state.pending_compiled = None
        cls._thread_state.pending_phase = None
        return compiled, llm_phase

    @classmethod
    def locate_visual_target(
        cls,
        target_description: str,
        image_data_url: str,
        width: int,
        height: int,
        *,
        model_name: Optional[str] = None,
        som_enabled: bool = False,
    ) -> Dict[str, Any]:
        """Run an isolated single-turn vision lookup without full browser conversation history."""
        resolved_model = (
            model_name
            or os.environ.get("ATLAS_VISION_MODEL", "").strip()
            or None
        )
        som_note = (
            " Numbered [ref] boxes may appear over known interactive elements."
            if som_enabled
            else ""
        )
        prompt = (
            f"Locate the UI control described as: {target_description!r}.{som_note}\n"
            f"Image dimensions: {width}x{height} CSS pixels (x=0..{max(width - 1, 0)}, y=0..{max(height - 1, 0)}).\n"
            "Return ONLY valid JSON: "
            '{"found": true/false, "x": <number>, "y": <number>, "normalized": false, '
            '"target_description": "<short visual description>", "confidence": <0.0-1.0>}.'
        )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                ],
            }
        ]
        raw, _ = cls._call_with_meta(messages, model_name=resolved_model, max_tokens=512)
        parsed = cls._load_json(raw)
        return parsed if isinstance(parsed, dict) else {"found": False, "raw": raw}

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
                from memory.retention import get_retention_context, scrub_sensitive_text

                rctx = get_retention_context()
                if rctx is not None and (rctx.content_suppressed or rctx.diagnostic_mode == "minimized"):
                    logger.error("Unable to parse LLM response: <omitted_by_retention>")
                else:
                    logger.error("Unable to parse LLM response: {}", scrub_sensitive_text(str(raw), rctx))
            return parsed
        except Exception as exc:
            from memory.retention import scrub_sensitive_text

            logger.error("LLM decision failed: {}", scrub_sensitive_text(str(exc)))
            _record_event(
                "LLM",
                "decision_failed",
                error_type=type(exc).__name__,
                error=scrub_sensitive_text(str(exc)),
            )
            return LLMResponse(
                type=LLMResponseType.PARSE_ERROR,
                raw=scrub_sensitive_text(str(exc)),
                parse_error=scrub_sensitive_text(str(exc)),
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

    @staticmethod
    def _extract_usage(usage_obj: Any) -> Dict[str, Any]:
        if usage_obj is None:
            return {}
        return extract_usage_telemetry(usage_obj)

    @staticmethod
    def _measure_messages(
        request_messages: List[Dict[str, Any]], attached_images: List[str]
    ) -> Dict[str, Any]:
        def _text_len(content: Any) -> int:
            if isinstance(content, str):
                return len(content)
            if isinstance(content, list):
                total = 0
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        total += len(str(part.get("text") or ""))
                return total
            return len(str(content or ""))

        def _last_text(content: Any) -> str:
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        return str(part.get("text") or "")
            return ""

        lengths = [_text_len(m.get("content")) for m in request_messages]
        system_chars = lengths[0] if request_messages and request_messages[0].get("role") == "system" else 0
        state_chars = lengths[-1] if request_messages else 0
        start_hist = 1 if system_chars else 0
        history_chars = sum(lengths[start_hist:-1]) if len(lengths) > start_hist + 1 else 0

        state_key_chars: Dict[str, int] = {}
        browser_state_key_chars: Dict[str, int] = {}
        if request_messages:
            last_txt = _last_text(request_messages[-1].get("content"))
            if "\n\n[Vision Coordinate Guide]" in last_txt:
                last_txt = last_txt.split("\n\n[Vision Coordinate Guide]", 1)[0]
            try:
                parsed = json.loads(last_txt)
                if isinstance(parsed, dict):
                    state_key_chars = {
                        str(k): len(json.dumps(v, ensure_ascii=False, default=str))
                        for k, v in parsed.items()
                    }
                    bs = parsed.get("browser_state")
                    if isinstance(bs, dict):
                        browser_state_key_chars = {
                            str(k): len(json.dumps(v, ensure_ascii=False, default=str))
                            for k, v in bs.items()
                        }
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

        return {
            "message_count": len(request_messages),
            "system_chars": system_chars,
            "history_chars": history_chars,
            "state_chars": state_chars,
            "prompt_chars": sum(lengths),
            "attached_image_count": len(attached_images),
            "attached_image_approx_bytes": sum(len(img) * 3 // 4 for img in attached_images),
            "state_key_chars": state_key_chars,
            "browser_state_key_chars": browser_state_key_chars,
        }

    @classmethod
    def _call_with_meta(
        cls,
        messages: Union[str, List[Dict[str, str]]],
        model_name: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> Tuple[str, Optional[str]]:
        compiled, llm_phase = cls._consume_pending_compiled()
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
        if compiled is not None and (
            not request_messages
            or request_messages[0].get("role") != "system"
            or request_messages[0].get("content") != compiled.system_text
        ):
            compiled = None

        mod = _trace_mod()
        clean_messages, attached_images = (
            mod.sanitize_messages_for_trace(request_messages)
            if mod is not None
            else (request_messages, [])
        )
        msg_stats = cls._measure_messages(request_messages, attached_images)
        base_url = os.environ.get("BASE_URL")
        resolved_max_tokens = (
            max_tokens if max_tokens is not None else _default_max_tokens()
        )
        request_timeout = _default_timeout_seconds()
        hard_timeout = request_timeout + 15.0
        last_error: Optional[Exception] = None

        for model in models:
            caps = resolve_provider_capabilities(model, base_url, client_kind="litellm")
            trace_meta = compiled_trace_metadata(
                compiled,
                dynamic_chars=max(0, msg_stats["prompt_chars"] - msg_stats["system_chars"]),
                system_chars=msg_stats["system_chars"],
                provider=caps.provider_name,
                cache_capability_state=caps.capability_state,
                rulebook_enabled=flag_enabled("ATLAS_RULEBOOK_ENABLED", True),
                system_prompt_override=(compiled is None and msg_stats["system_chars"] > 0),
            )
            cache_kwargs, cache_messages, cache_applied = build_provider_cache_request_options(
                capabilities=caps,
                compiled=compiled,
                agent_role="browser",
                phase=llm_phase,
                model=model,
                messages=request_messages,
            )
            for attempt in range(3):
                rem_budget = remaining_seconds()
                if rem_budget is not None and rem_budget <= 1.0:
                    raise TimeoutError("Execution budget exhausted before browser LLM call.")
                bounded_timeout = clamp_timeout(request_timeout, minimum_seconds=2.0)
                bounded_hard = bounded_timeout + 5.0 if rem_budget is not None else hard_timeout
                started = time.monotonic()
                try:
                    kwargs: Dict[str, Any] = {
                        "model": model,
                        "messages": cache_messages,
                        "temperature": 0.0,
                        "max_tokens": resolved_max_tokens,
                        "response_format": {"type": "json_object"},
                        "stream": False,
                        "timeout": bounded_timeout,
                        "num_retries": 0,
                        **cache_kwargs,
                    }
                    if os.environ.get("BASE_URL"):
                        kwargs["api_base"] = os.environ["BASE_URL"]
                    if os.environ.get("API_KEY"):
                        kwargs["api_key"] = os.environ["API_KEY"]

                    _record_event(
                        "LLM",
                        "request_started",
                        agent="browser",
                        llm_phase=llm_phase,
                        model=model,
                        attempt=attempt + 1,
                        messages=clean_messages,
                        attached_images=attached_images,
                        temperature=kwargs["temperature"],
                        max_tokens=kwargs["max_tokens"],
                        response_format=kwargs["response_format"],
                        timeout_seconds=request_timeout,
                        cache_key_applied=cache_applied,
                        **msg_stats,
                        **trace_meta,
                    )
                    logger.debug(
                        "Calling browser model={} attempt={} messages={} prompt_chars={}",
                        model,
                        attempt + 1,
                        len(request_messages),
                        msg_stats["prompt_chars"],
                    )
                    raise_if_cancelled()

                    def _invoke_browser(req_kwargs: Dict[str, Any]):
                        executor = ThreadPoolExecutor(max_workers=1)
                        future = executor.submit(litellm.completion, **req_kwargs)
                        try:
                            return wait_future_cancellable(future, timeout=bounded_hard)
                        except FuturesTimeoutError as exc:
                            raise TimeoutError(
                                f"LLM call to {model} exceeded {bounded_hard:g}s wall-clock deadline."
                            ) from exc
                        finally:
                            executor.shutdown(wait=False, cancel_futures=True)

                    try:
                        response = _invoke_browser(kwargs)
                    except RunCancelledError:
                        raise
                    except Exception as req_exc:
                        if cache_applied and is_cache_parameter_rejection(req_exc):
                            _record_event(
                                "LLM",
                                "cache_param_fallback",
                                agent="browser",
                                llm_phase=llm_phase,
                                model=model,
                                provider=caps.provider_name,
                                error_type=type(req_exc).__name__,
                                error=str(req_exc),
                            )
                            kwargs = strip_cache_options(kwargs, request_messages)
                            cache_kwargs = {}
                            cache_messages = request_messages
                            cache_applied = False
                            response = _invoke_browser(kwargs)
                        else:
                            raise
                    choice = response.choices[0]
                    content = choice.message.content or ""
                    reasoning_content = getattr(choice.message, "reasoning_content", None) or ""
                    finish_reason = getattr(choice, "finish_reason", None)
                    usage = cls._extract_usage(getattr(response, "usage", None))
                    _record_event(
                        "LLM",
                        "response_received",
                        agent="browser",
                        llm_phase=llm_phase,
                        model=model,
                        response_model=getattr(response, "model", None),
                        response_id=getattr(response, "id", None),
                        system_fingerprint=getattr(response, "system_fingerprint", None),
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        finish_reason=finish_reason,
                        raw=content or "{}",
                        raw_chars=len(content),
                        reasoning_content=reasoning_content or None,
                        reasoning_chars=len(reasoning_content),
                        usage=usage,
                        rulebook_version=(compiled.rulebook_version if compiled else None),
                        rulebook_hash=(compiled.rulebook_hash if compiled else None),
                    )
                    return (content or "{}"), finish_reason
                except RunCancelledError:
                    raise
                except Exception as exc:
                    last_error = exc
                    _record_event(
                        "LLM",
                        "response_failed",
                        agent="browser",
                        llm_phase=llm_phase,
                        model=model,
                        attempt=attempt + 1,
                        duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                        timeout_seconds=request_timeout,
                        prompt_chars=msg_stats["prompt_chars"],
                        message_count=msg_stats["message_count"],
                        error_type=type(exc).__name__,
                        error=str(exc),
                        rulebook_version=(compiled.rulebook_version if compiled else None),
                        rulebook_hash=(compiled.rulebook_hash if compiled else None),
                    )
                    if isinstance(
                        exc, (litellm.BadRequestError, litellm.AuthenticationError)
                    ):
                        break
                    if attempt < 2:
                        rem = remaining_seconds()
                        if rem is not None and rem <= 2.0:
                            break
                        delay = 1.0 * (2**attempt) + random.uniform(0, 0.5)
                        if rem is not None:
                            delay = min(delay, max(0.1, rem - 1.0))
                        logger.warning(
                            "Model {} failed; retrying in {:.2f}s: {}",
                            model,
                            delay,
                            type(exc).__name__,
                        )
                        time.sleep(delay)
                    else:
                        logger.warning("Model {} exhausted retries: {}", model, type(exc).__name__)

        raise last_error or RuntimeError("All configured browser models failed.")
