from typing import Any, Dict, Callable
from ..com_context import com_initialized
from ..models import ToolCall, ToolResult, ExecutionError, ErrorType, ToolStatus
from .observation import ObservationTools
from .interaction import InteractionTools
from .application import ApplicationTools
from .system import SystemTools, is_read_only_powershell
from .sync import SyncTools


class ToolRegistry:
    READ_ONLY = "READ_ONLY"
    INPUT_SEQUENCE = "INPUT_SEQUENCE"
    SINGLE_ONLY = "SINGLE_ONLY"

    _read_only_tools = {
        "get_active_window_info",
        "get_clipboard_content",
        "get_cursor_position",
        "get_screenshot",
        "get_ui_tree",
        "list_all_windows",
        "find_applications",
        "list_processes",
        "read_file",
    }
    _input_tools = {
        "click_element",
        "keyboard_type",
        "keyboard_shortcut",
        "mouse_scroll",
        "type_in_element",
    }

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

    def batch_policy(self, tool_call: ToolCall) -> str:
        if tool_call.tool_name == "run_powershell":
            command = tool_call.arguments.get("command", "")
            return self.READ_ONLY if is_read_only_powershell(command) else self.SINGLE_ONLY
        if tool_call.tool_name in self._read_only_tools:
            return self.READ_ONLY
        if tool_call.tool_name in self._input_tools:
            return self.INPUT_SEQUENCE
        return self.SINGLE_ONLY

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
            with com_initialized():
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
