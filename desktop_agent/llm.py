import os
import json
import base64
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from enum import Enum
from pydantic import BaseModel, Field, ValidationError
from openai import OpenAI
from dotenv import load_dotenv
from .models import ToolCall, ExecutionError, ErrorType
from .tracer import record_event
from .prompts import SYSTEM_PROMPT


load_dotenv()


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


class LLMEngine:
    _client: Optional[OpenAI] = None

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
    ) -> LLMResponse:
        try:
            if image_path:
                raw = cls.call(context, image_path, timeout=timeout) if timeout else cls.call(context, image_path)
            else:
                raw = cls.call(context, timeout=timeout) if timeout else cls.call(context)
            response = cls.parse_response(raw)
            record_event(
                "LLM",
                "decision_parsed",
                response_type=response.type,
                intent=response.intent,
                tool_call=response.tool_call,
                evidence=response.evidence,
                reason=response.reason,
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

    @classmethod
    def parse_response(cls, raw: str) -> LLMResponse:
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
                )
            elif data.get("milestone_satisfied") is True:
                return LLMResponse(
                    type=LLMResponseType.MILESTONE_SATISFIED,
                    evidence=data.get("evidence", ""),
                )
            elif "milestone_satisfied" in data:
                return LLMResponse(
                    type=LLMResponseType.MILESTONE_NOT_SATISFIED,
                    raw=raw,
                    evidence=data.get("evidence", ""),
                )
            elif data.get("task_complete") is True:
                return LLMResponse(
                    type=LLMResponseType.TASK_COMPLETE,
                    action_ids=data.get("action_ids", []),
                    observation_ids=data.get("observation_ids", []),
                    answer=data.get("answer", ""),
                    evidence=data.get("evidence", ""),
                )
            elif data.get("needs_human") is True:
                return LLMResponse(
                    type=LLMResponseType.NEEDS_HUMAN, reason=data.get("reason", "")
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
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw, reason=reason)

    @staticmethod
    def _extract_usage(response: Any) -> tuple[Dict[str, int], Optional[Dict[str, Any]]]:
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
        return usage, raw_usage

    @classmethod
    def call(
        cls,
        prompt: str,
        image_path: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> str:
        model_name = (
            os.environ.get("DESKTOP_EXECUTION_MODELS")
            or os.environ.get("EXECUTION_MODELS_FULL")
            or "qwen.qwen3-235b-a22b-2507"
        ).split(",")[0].strip()
        if model_name.startswith("openai/"):
            model_name = model_name[7:]
        try:
            max_tokens = max(int(os.environ.get("DESKTOP_LLM_MAX_TOKENS", "2048")), 256)
        except ValueError:
            max_tokens = 2048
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

        started = time.monotonic()
        record_event(
            "LLM", "request_started", model=model_name, system_prompt=SYSTEM_PROMPT,
            prompt=prompt, image_path=image_path,
            system_chars=len(SYSTEM_PROMPT),
            prompt_chars=len(prompt),
            total_prompt_chars=len(SYSTEM_PROMPT) + len(prompt),
        )
        try:
            request = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
                "temperature": 0.0,
                "max_tokens": max_tokens,
                "response_format": {"type": "json_object"},
            }
            if timeout:
                request["timeout"] = timeout
            response = cls.get_client().chat.completions.create(**request)
            choice = response.choices[0]
            raw = choice.message.content
            reasoning_content = getattr(choice.message, "reasoning_content", None) or ""
            usage, raw_usage = cls._extract_usage(response)
            record_event(
                "LLM",
                "response_received",
                model=model_name,
                response_model=getattr(response, "model", None),
                response_id=getattr(response, "id", None),
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                finish_reason=getattr(choice, "finish_reason", None),
                usage=usage,
                raw_usage=raw_usage,
                raw=raw,
                raw_chars=len(raw) if isinstance(raw, str) else 0,
                reasoning_content=reasoning_content or None,
                reasoning_chars=len(reasoning_content),
            )
            return raw
        except Exception as error:
            record_event(
                "LLM",
                "response_failed",
                model=model_name,
                duration_ms=round((time.monotonic() - started) * 1000.0, 2),
                error_type=type(error).__name__,
                error=str(error),
            )
            raise
