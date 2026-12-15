import os
import json
import base64
from pathlib import Path
from typing import List, Optional
from enum import Enum
from pydantic import BaseModel, Field
from openai import OpenAI
from dotenv import load_dotenv
from .models import ToolCall, ExecutionError, ErrorType
from .tracer import record_event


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
    def decide(cls, context: str, image_path: Optional[str] = None) -> LLMResponse:
        try:
            raw = cls.call(context, image_path) if image_path else cls.call(context)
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
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=str(e))

    @classmethod
    def parse_response(cls, raw: str) -> LLMResponse:
        try:
            data = json.loads(raw)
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
                    answer=data.get("answer", ""),
                    evidence=data.get("evidence", ""),
                )
            elif data.get("needs_human") is True:
                return LLMResponse(
                    type=LLMResponseType.NEEDS_HUMAN, reason=data.get("reason", "")
                )
            else:
                return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw)
        except (ValueError, TypeError, KeyError):
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw)

    @classmethod
    def call(cls, prompt: str, image_path: Optional[str] = None) -> str:
        model_name = os.environ.get("EXECUTION_MODELS_FULL", "qwen.qwen3-235b-a22b-2507").split(",")[0].strip()
        if model_name.startswith("openai/"):
            model_name = model_name[7:]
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

        record_event("LLM", "request_started", model=model_name, prompt=prompt, image_path=image_path)
        try:
            response = cls.get_client().chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": content}],
                response_format={"type": "json_object"},
            )
            raw = response.choices[0].message.content
            record_event("LLM", "response_received", model=model_name, raw=raw)
            return raw
        except Exception as error:
            record_event(
                "LLM",
                "response_failed",
                model=model_name,
                error_type=type(error).__name__,
                error=str(error),
            )
            raise
