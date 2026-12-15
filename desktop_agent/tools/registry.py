from typing import Any, Dict, Callable
from ..models import ToolCall, ToolResult, ExecutionError, ErrorType, ToolStatus
from .observation import ObservationTools
from .interaction import InteractionTools
from .application import ApplicationTools
from .system import SystemTools
from .sync import SyncTools


class ToolRegistry:
    def __init__(self):
        self.obs_tools = ObservationTools()
        self.interact_tools = InteractionTools()
        self.app_tools = ApplicationTools()
        self.system_tools = SystemTools()
        self.sync_tools = SyncTools()

        self.tools: Dict[str, Callable] = {}
        self._register_tools(self.obs_tools)
        self._register_tools(self.interact_tools)
        self._register_tools(self.app_tools)
        self._register_tools(self.system_tools)
        self._register_tools(self.sync_tools)

    def _register_tools(self, tool_group: Any):
        for attr_name in dir(tool_group):
            if not attr_name.startswith("_"):
                method = getattr(tool_group, attr_name)
                if callable(method):
                    self.tools[attr_name] = method

    def execute(self, tool_call: ToolCall) -> ToolResult:
        if tool_call.tool_name not in self.tools:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.VALIDATION_ERROR,
                    message=f"Tool {tool_call.tool_name} not found in registry.",
                ),
            )

        tool_fn = self.tools[tool_call.tool_name]
        try:
            output = tool_fn(**tool_call.arguments)
            if isinstance(output, ToolResult):
                return output

            if isinstance(output, bool) and not output:
                status = (
                    ToolStatus.TIMED_OUT
                    if tool_call.tool_name == "wait_until"
                    else ToolStatus.NOT_FOUND
                    if tool_call.tool_name in {"launch_application", "open_application", "focus_window"}
                    else ToolStatus.FAILED
                )
                return ToolResult(
                    success=False,
                    status=status,
                    output=output,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=f"{tool_call.tool_name} did not complete successfully.",
                    ),
                    execution_method=tool_call.tool_name,
                )

            if isinstance(output, str) and output.startswith(("Error ", "Error:")):
                return ToolResult(
                    success=False,
                    status=ToolStatus.FAILED,
                    output=output,
                    error=ExecutionError(
                        type=ErrorType.SYSTEM_ERROR,
                        message=output,
                    ),
                    execution_method=tool_call.tool_name,
                )

            return ToolResult(
                success=True,
                status=ToolStatus.SUCCEEDED,
                output=output,
                execution_method=tool_call.tool_name,
            )
        except (TypeError, ValueError) as e:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.VALIDATION_ERROR,
                    message=f"Invalid arguments for {tool_call.tool_name}: {str(e)}",
                ),
            )
        except Exception as e:
            return ToolResult(
                success=False,
                status=ToolStatus.FAILED,
                error=ExecutionError(
                    type=ErrorType.SYSTEM_ERROR,
                    message=f"Error executing {tool_call.tool_name}: {str(e)}",
                ),
            )
