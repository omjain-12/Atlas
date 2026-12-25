import unittest
from unittest.mock import MagicMock, patch

from desktop_agent.models import ToolCall, WindowRef
from desktop_agent.context import ContextManager
from desktop_agent.tools.application import ApplicationTools
from desktop_agent.tools.interaction import InteractionTools
from desktop_agent.tools.registry import ToolRegistry
from desktop_agent.tools.references import (
    coerce_window_ref,
    describe_window,
    normalize_element_locator,
    resolve_window,
)


class FakeWindow:
    NativeWindowHandle = 1234
    ProcessId = 55
    Name = "Calculator"
    AutomationId = "CalculatorRoot"

    def SetFocus(self):
        return True


class TestWindowReference(unittest.TestCase):
    def test_window_ref_uses_native_identity(self):
        reference = describe_window(FakeWindow())
        self.assertEqual(
            reference,
            WindowRef(
                hwnd=1234,
                title="Calculator",
                process_id=55,
                automation_id="CalculatorRoot",
            ),
        )

    def test_resolve_window_prefers_hwnd(self):
        control = FakeWindow()
        with patch(
            "desktop_agent.tools.references.auto.ControlFromHandle",
            return_value=control,
        ) as from_handle:
            resolved = resolve_window({"hwnd": 1234, "title": "Calculator"})
        self.assertIs(resolved, control)
        from_handle.assert_called_once_with(1234)

    def test_element_ref_is_normalized_to_uia_keys(self):
        parent, locator = normalize_element_locator(
            {
                "name": "Equals",
                "control_type": "ButtonControl",
                "automation_id": "equalsButton",
            }
        )
        self.assertIsNone(parent)
        self.assertEqual(locator["Name"], "Equals")
        self.assertEqual(locator["AutomationId"], "equalsButton")

    def test_focus_window_requires_foreground_verification(self):
        tool = ApplicationTools()
        with patch(
            "desktop_agent.tools.application.resolve_window",
            return_value=FakeWindow(),
        ), patch(
            "desktop_agent.tools.application.is_foreground_window",
            return_value=False,
        ):
            self.assertFalse(tool.focus_window({"hwnd": 1234}))

    def test_tool_prompt_exposes_reference_models(self):
        tools = ContextManager.format_tools(ToolRegistry())
        self.assertIn("WindowRef", tools)
        self.assertIn("ElementRef", tools)
        self.assertIn("double_click_element", tools)

    def test_double_click_element_resolves_and_acts_once(self):
        control = MagicMock()
        control.Exists.return_value = True
        with patch("desktop_agent.tools.interaction.normalize_element_locator", return_value=(None, {"Name": "report.txt"})), patch(
            "desktop_agent.tools.interaction.auto.Control", return_value=control
        ) as lookup:
            result = ToolRegistry().execute(ToolCall(
                tool_name="double_click_element",
                arguments={"element_ref": {"name": "report.txt"}},
            ))
        self.assertTrue(result.success)
        lookup.assert_called_once_with(searchFromControl=None, Name="report.txt")
        control.DoubleClick.assert_called_once_with()

    def test_double_click_element_missing_target_fails(self):
        control = MagicMock()
        control.Exists.return_value = False
        with patch("desktop_agent.tools.interaction.auto.Control", return_value=control):
            self.assertFalse(InteractionTools().double_click_element({"name": "missing"}))
        control.DoubleClick.assert_not_called()


if __name__ == "__main__":
    unittest.main()
