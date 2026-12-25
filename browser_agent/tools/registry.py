import hashlib
import inspect
import json
import time
import warnings
from dataclasses import dataclass
from typing import Any, Literal, Optional, Union, get_args, get_origin, get_type_hints

from loguru import logger
from pydantic import ConfigDict, ValidationError, create_model

from capabilities.budget import clamp_timeout_ms
from capabilities.runtime_flags import flag_enabled

from ..models import (
    ErrorType,
    ExecutionError,
    InteractionMethod,
    RiskLevel,
    ToolResult,
    VerificationLevel,
)
from .artifact_tools import ArtifactTools
from .base import ToolRuntime, bounded
from .core_tools import CoreTools
from .inspection_tools import InspectionTools
from .interaction_tools import InteractionTools
from .tab_tools import TabTools


@dataclass
class ToolDefinition:
    function: Any
    parameter_model: Any
    description: str
    ends_batch: bool
    domains: tuple
    capabilities: tuple
    timeout_ms: int
    mutating: bool
    risk_level: RiskLevel
    interaction_method: Optional[InteractionMethod]

    def describe(self, name: str):
        return {
            "name": name,
            "description": self.description,
            "parameters": self.parameter_model.model_json_schema(),
            "ends_batch": self.ends_batch,
            "mutating": self.mutating,
            "risk_level": self.risk_level.value,
        }

    @staticmethod
    def _short_type(annotation: Any) -> str:
        origin = get_origin(annotation)
        if origin is Literal:
            vals = get_args(annotation)
            return "|".join(repr(v) for v in vals)
        if origin is Union:
            args = [a for a in get_args(annotation) if a is not type(None)]
            return "|".join(ToolDefinition._short_type(a) for a in args) or "any"
        if hasattr(annotation, "__name__"):
            return annotation.__name__
        return str(annotation).replace("typing.", "")

    def describe_compact(self, name: str) -> str:
        params = []
        for field_name, field_info in self.parameter_model.model_fields.items():
            opt = "?" if not field_info.is_required() else ""
            t_str = self._short_type(field_info.annotation)
            params.append(f"{field_name}{opt}:{t_str}")
        doc = (self.description or "").strip().splitlines()[0] if self.description else ""
        flags = []
        if self.ends_batch:
            flags.append("ends_batch")
        if self.risk_level == RiskLevel.HIGH:
            flags.append("high_risk")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        return f"- {name}({', '.join(params)}){flag_str}: {doc}"


class BrowserToolRegistry:
    def __init__(self, session_manager, attempt_dir=None, context=None):
        self.session = session_manager
        self.runtime = (
            ToolRuntime(session_manager, attempt_dir=attempt_dir, context=context)
            if (attempt_dir is not None or context is not None)
            else ToolRuntime(session_manager)
        )
        self.definitions = {}
        self.tools = {}
        for group in (
            CoreTools,
            InteractionTools,
            InspectionTools,
            TabTools,
            ArtifactTools,
        ):
            instance = group(self.runtime)
            for name, function in inspect.getmembers(instance, inspect.ismethod):
                options = getattr(function, "tool_options", None)
                if options is not None:
                    self._register(name, function, options)

    def _register(self, name: str, function: Any, options: dict) -> None:
        hints = get_type_hints(function)
        fields = {
            param: (
                hints.get(param, Any),
                p.default if p.default is not inspect.Parameter.empty else ...,
            )
            for param, p in inspect.signature(function).parameters.items()
        }
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r'Field name "schema".*')
            model = create_model(
                name + "Parameters", __config__=ConfigDict(extra="forbid"), **fields
            )
        self.definitions[name] = ToolDefinition(
            function=function,
            parameter_model=model,
            description=inspect.getdoc(function) or "",
            **options,
        )
        self.tools[name] = function

    def _allowed(self, definition: ToolDefinition) -> bool:
        if definition.domains and self.runtime.host() not in definition.domains:
            return False
        if definition.capabilities:
            obs = self.runtime.observation
            if obs is None or obs.page_capability not in definition.capabilities:
                return False
        return True

    def describe(self):
        return [
            definition.describe(name)
            for name, definition in sorted(self.definitions.items(), key=lambda kv: kv[0])
            if self._allowed(definition)
        ]

    def describe_compact(self, include_all: bool = True) -> str:
        lines = [
            definition.describe_compact(name)
            for name, definition in sorted(self.definitions.items(), key=lambda kv: kv[0])
            if include_all or self._allowed(definition)
        ]
        return "\n".join(lines)

    def tools_schema_hash(self, include_all: bool = True) -> str:
        compact = self.describe_compact(include_all=include_all)
        return hashlib.sha256(compact.encode("utf-8")).hexdigest()[:16] if compact else ""

    def bind(self, observation) -> None:
        self.runtime.bind(observation)

    def execute(self, tool_call) -> ToolResult:
        started = time.monotonic()
        definition = self.definitions.get(tool_call.tool_name)
        if definition is None:
            return self._error(
                ErrorType.VALIDATION_ERROR,
                "Unknown tool: " + tool_call.tool_name,
                mutating=False,
            )
        try:
            if not self._allowed(definition):
                return self._error(
                    ErrorType.POLICY_DENIAL,
                    "Tool unavailable in current page context.",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                    mutating=definition.mutating,
                    ends_batch=definition.ends_batch,
                    interaction_method=definition.interaction_method,
                    risk_level=definition.risk_level,
                )
            parameters = definition.parameter_model.model_validate(tool_call.arguments)
            page_url = str(getattr(self.session.get_active_page(), "url", "") or "")
            if definition.mutating and getattr(self.runtime, "memory_grant_recheck", None) is not None:
                check_url = (
                    str(getattr(parameters, "url", "") or "")
                    if tool_call.tool_name == "navigate"
                    else page_url
                )
                try:
                    self.runtime.revalidate_memory_grant(
                        operation=tool_call.tool_name,
                        target_url=check_url,
                    )
                except Exception as exc:
                    return self._error(
                        ErrorType.POLICY_DENIAL,
                        f"Memory grant denied or invalidated before tool execution: {exc}",
                        duration_ms=(time.monotonic() - started) * 1000.0,
                        mutating=definition.mutating,
                        ends_batch=definition.ends_batch,
                        interaction_method=definition.interaction_method,
                        risk_level=definition.risk_level,
                    )
            if (
                definition.mutating
                and tool_call.tool_name not in {"navigate", "go_back", "go_forward", "reload", "switch_tab", "scroll", "scroll_to_text", "scroll_to_element"}
                and flag_enabled("ATLAS_RECONCILE_WRITES_ENABLED", True)
            ):
                halted = getattr(self.runtime, "halted_objects", set()) or set()
                ledger = getattr(self.runtime, "action_ledger", None)
                blocked = ledger.is_object_blocked(object_key=page_url) if ledger else None
                if page_url in halted or (blocked is not None and blocked.status.value == "halted"):
                    return self._error(
                        ErrorType.POLICY_DENIAL,
                        f"Further mutations halted on {page_url} pending unresolved write reconciliation.",
                        duration_ms=(time.monotonic() - started) * 1000.0,
                        mutating=definition.mutating,
                        ends_batch=definition.ends_batch,
                        interaction_method=definition.interaction_method,
                        risk_level=definition.risk_level,
                    )
            bounded_timeout_ms = clamp_timeout_ms(definition.timeout_ms, minimum_ms=500)
            self.session.get_active_page().set_default_timeout(bounded_timeout_ms)
            output = definition.function(**parameters.model_dump())
            duration_ms = (time.monotonic() - started) * 1000.0

            interaction_method = self._resolve_interaction_method(output, definition)
            verification_level = self._resolve_verification_level(output, definition)

            if tool_call.tool_name in {"extract", "read_page_content"} and isinstance(output, dict):
                content_id = self.runtime.retain(output)
                output = {**output, "content_id": content_id}

            preview = bounded(output)
            if preview is not output:
                content_id = self.runtime.retain(output)
                preview["content_id"] = content_id

            logger.debug(
                "Tool result {}: {}",
                tool_call.tool_name,
                json.dumps(preview, ensure_ascii=False, default=str)[:1500],
            )
            return ToolResult(
                success=True,
                output=preview,
                execution_method=tool_call.tool_name,
                interaction_method=interaction_method,
                verification_level=verification_level,
                metadata={
                    "ends_batch": definition.ends_batch,
                    "mutating": definition.mutating,
                    "risk_level": definition.risk_level.value,
                    "duration_ms": round(duration_ms, 2),
                },
            )
        except (ValidationError, ValueError, TypeError) as exc:
            return self._error(
                ErrorType.VALIDATION_ERROR,
                str(exc),
                duration_ms=(time.monotonic() - started) * 1000.0,
                mutating=definition.mutating,
                ends_batch=definition.ends_batch,
                interaction_method=definition.interaction_method,
                risk_level=definition.risk_level,
            )
        except Exception as exc:
            return self._error(
                ErrorType.SYSTEM_ERROR,
                str(exc),
                duration_ms=(time.monotonic() - started) * 1000.0,
                mutating=definition.mutating,
                ends_batch=definition.ends_batch,
                interaction_method=definition.interaction_method,
                risk_level=definition.risk_level,
            )

    @staticmethod
    def _resolve_interaction_method(
        output: Any, definition: ToolDefinition
    ) -> Optional[InteractionMethod]:
        if isinstance(output, dict) and output.get("interaction_method"):
            try:
                return InteractionMethod(output["interaction_method"])
            except ValueError:
                pass
        return definition.interaction_method

    @staticmethod
    def _resolve_verification_level(
        output: Any, definition: ToolDefinition
    ) -> VerificationLevel:
        if isinstance(output, dict):
            raw_level = output.get("verification_level")
            if raw_level:
                try:
                    return VerificationLevel(raw_level)
                except ValueError:
                    pass
            if output.get("verified") is True:
                return VerificationLevel.VERIFIED
            if output.get("verified") is False or output.get("executed") is True:
                return VerificationLevel.EXECUTED
        return (
            VerificationLevel.EXECUTED
            if definition.mutating
            else VerificationLevel.OBSERVED
        )

    @staticmethod
    def _error(
        kind: ErrorType,
        message: str,
        duration_ms: float = 0.0,
        mutating: bool = False,
        ends_batch: bool = False,
        interaction_method: Optional[InteractionMethod] = None,
        risk_level: RiskLevel = RiskLevel.LOW,
    ) -> ToolResult:
        return ToolResult(
            success=False,
            interaction_method=interaction_method,
            error=ExecutionError(type=kind, message=message),
            metadata={
                "duration_ms": round(duration_ms, 2),
                "mutating": mutating,
                "ends_batch": ends_batch,
                "risk_level": risk_level.value,
            },
        )
