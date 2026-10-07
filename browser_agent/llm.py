import os
import json
import requests
from typing import Optional, Dict, Any, List
from enum import Enum
from pydantic import BaseModel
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
    tool_calls: Optional[List[ToolCall]] = None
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
    @classmethod
    def decide(cls, context: str) -> LLMResponse:
        logger.debug("Requesting decision from Gemini LLM (REST API)...")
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
            if raw.startswith("```json"): raw = raw[7:]
            if raw.startswith("```"): raw = raw[3:]
            if raw.endswith("```"): raw = raw[:-3]
            raw = raw.strip()
            
            data = json.loads(raw)
            if "tool_calls" in data:
                return LLMResponse(
                    type=LLMResponseType.TOOL_CALL,
                    tool_calls=[ToolCall(**tc) for tc in data["tool_calls"]],
                    intent=data.get("intent", ""),
                )
            # Support backwards compatibility for single tool_call
            elif "tool_call" in data:
                return LLMResponse(
                    type=LLMResponseType.TOOL_CALL,
                    tool_calls=[ToolCall(**data["tool_call"])],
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
        except Exception as e:
            logger.error(f"Parse error: {e}")
            return LLMResponse(type=LLMResponseType.PARSE_ERROR, raw=raw)

    @classmethod
    def call(cls, prompt: str) -> str:
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("GEMINI_API_KEY not found in environment")
            
        model_name = os.environ.get("LLM_MODEL", "gemini-1.5-flash")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "maxOutputTokens": 1024
            }
        }
        
        try:
            res = requests.post(url, json=payload)
            res.raise_for_status()
            data = res.json()
            if "candidates" in data and len(data["candidates"]) > 0:
                parts = data["candidates"][0].get("content", {}).get("parts", [])
                if parts:
                    return parts[0].get("text", "{}")
            return "{}"
        except Exception as e:
            logger.error(f"Error calling Gemini REST API: {e}")
            if hasattr(e, 'response') and e.response:
                logger.error(f"Response: {e.response.text}")
            raise
