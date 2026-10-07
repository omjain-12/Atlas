import os
import json
from typing import Optional, Dict, Any
from enum import Enum
from pydantic import BaseModel
import google.generativeai as genai
from .models import ToolCall
from loguru import logger

class LLMResponseType(str, Enum):
    TOOL_CALL = "TOOL_CALL"
    MILESTONE_SATISFIED = "MILESTONE_SATISFIED"
    MILESTONE_FAILED = "MILESTONE_FAILED"
    NEEDS_REPLANNING = "NEEDS_REPLANNING"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    PARSE_ERROR = "PARSE_ERROR"


class LLMResponse(BaseModel):
    type: LLMResponseType
    raw: Optional[str] = None
    tool_call: Optional[ToolCall] = None
    intent: Optional[str] = None
    evidence: Optional[str] = None
    reason: Optional[str] = None
    
    def is_tool_call(self):
        return self.type == LLMResponseType.TOOL_CALL
        
    def is_milestone_satisfied(self):
        return self.type == LLMResponseType.MILESTONE_SATISFIED
        
    def is_milestone_failed(self):
        return self.type == LLMResponseType.MILESTONE_FAILED
        
    def needs_replanning(self):
        return self.type in (LLMResponseType.NEEDS_REPLANNING, LLMResponseType.MILESTONE_FAILED)


class LLMEngine:
    _configured = False

    @classmethod
    def setup(cls):
        if not cls._configured:
            api_key = os.environ.get("GEMINI_API_KEY")
            genai.configure(api_key=api_key)
            cls._configured = True

    @classmethod
    def decide(cls, context: str) -> LLMResponse:
        logger.debug("Requesting decision from Gemini LLM...")
        try:
            raw = cls.call(context)
            logger.debug(f"Raw LLM Response: {raw}")
            parsed = cls.parse_response(raw)
            if parsed.type == LLMResponseType.PARSE_ERROR:
                logger.error(f"Failed to parse LLM response: {raw}")
            return parsed
        except Exception as e:
            logger.exception(f"LLM Error encountered: {e}")
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=str(e))

    @classmethod
    def parse_response(cls, raw: str) -> LLMResponse:
        try:
            # Strip markdown json blocks if the model wrapped it
            if raw.startswith("```json"):
                raw = raw[7:]
            if raw.startswith("```"):
                raw = raw[3:]
            if raw.endswith("```"):
                raw = raw[:-3]
            raw = raw.strip()
            
            data = json.loads(raw)
            if "tool_call" in data:
                return LLMResponse(
                    type=LLMResponseType.TOOL_CALL,
                    tool_call=ToolCall(**data["tool_call"]),
                    intent=data.get("intent", ""),
                )
            elif "milestone_satisfied" in data:
                return LLMResponse(
                    type=LLMResponseType.MILESTONE_SATISFIED,
                    evidence=data.get("evidence", ""),
                )
            elif "needs_replanning" in data or "milestone_failed" in data:
                return LLMResponse(
                    type=LLMResponseType.NEEDS_REPLANNING,
                    reason=data.get("reason", "Unknown failure reason"),
                )
            elif "needs_human" in data:
                return LLMResponse(
                    type=LLMResponseType.NEEDS_HUMAN, reason=data.get("reason", "")
                )
            else:
                return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw)
        except json.JSONDecodeError:
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw)

    @classmethod
    def call(cls, prompt: str) -> str:
        cls.setup()
        model_name = os.environ.get("LLM_MODEL", "gemini-1.5-flash")
        model = genai.GenerativeModel(model_name)
        
        try:
            response = model.generate_content(
                prompt,
                generation_config=genai.types.GenerationConfig(
                    temperature=0.0,
                    response_mime_type="application/json",
                    max_output_tokens=250
                )
            )
            # Safely get text, handling the case where Gemini returns an empty part
            try:
                return response.text
            except ValueError:
                return "{}"
        except Exception as e:
            logger.error(f"Error calling Gemini: {e}")
            raise
