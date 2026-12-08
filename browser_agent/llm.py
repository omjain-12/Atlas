import os
import json
import litellm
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
    def decide(cls, context: str, model_name: str = None) -> LLMResponse:
        logger.debug(f"Requesting decision from Bedrock LLM using model: {model_name or 'default'}...")
        try:
            raw = cls.call(context, model_name=model_name)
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
    def call(cls, prompt: str, model_name: str = None) -> str:
        if not model_name:
            model_name = os.environ.get("EXECUTION_MODELS_FULL", "openai/qwen.qwen3-235b-a22b-2507")
            
        import time
        import random
        from litellm.exceptions import ServiceUnavailableError

        models = [m.strip() for m in model_name.split(",") if m.strip()]
        
        if not models:
            raise ValueError("No valid models provided in model fallback list.")

        messages = [{"role": "user", "content": prompt}]
        
        last_error = None
        for model in models:
            logger.debug(f"Attempting completion with model: {model}")
            retries = 3
            base_delay = 1
            for attempt in range(retries):
                try:
                    kwargs = {
                        "model": model,
                        "messages": messages,
                        "temperature": 0.0,
                        "max_tokens": 1024,
                        "response_format": {"type": "json_object"},
                        "stream": True,
                    }
                    if os.environ.get("BASE_URL"):
                        kwargs["api_base"] = os.environ.get("BASE_URL")
                    if os.environ.get("API_KEY"):
                        kwargs["api_key"] = os.environ.get("API_KEY")

                    response = litellm.completion(**kwargs)
                    
                    content = ""
                    for chunk in response:
                        delta = chunk.choices[0].delta.content or ""
                        content += delta
                        # Future integration: UI streaming callback can be hooked here
                    
                    return content or "{}"
                except ServiceUnavailableError as e:
                    if attempt < retries - 1:
                        delay = base_delay * (2 ** attempt) + random.uniform(0, 0.5)
                        logger.warning(f"Model {model} overloaded (503). Retrying in {delay:.2f}s...")
                        time.sleep(delay)
                    else:
                        logger.warning(f"Model {model} failed after retries: {e}.")
                        last_error = e
                        break
                except Exception as e:
                    logger.warning(f"Model {model} failed: {e}.")
                    last_error = e
                    break
                
        logger.error(f"All fallback models failed. Last error: {last_error}")
        if last_error:
            raise last_error
        return "{}"
