import unittest
import os
import time
import subprocess
from unittest.mock import patch
from desktop_agent.tools.registry import ToolRegistry
from desktop_agent.models import ToolCall


class TestDesktopTools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Initialize the registry once for all tests
        cls.registry = ToolRegistry()

    def test_registry_invalid_tool(self):
        """Test that the registry properly blocks and reports unknown tools."""
        call = ToolCall(tool_name="made_up_tool", arguments={})
        result = self.registry.execute(call)
        self.assertFalse(result.success)
        self.assertEqual(result.error.type.value, "VALIDATION_ERROR")

    def test_system_run_powershell(self):
        """Test that PowerShell commands can execute and capture output."""
        call = ToolCall(
            tool_name="run_powershell", arguments={"command": "echo 'hello test'"}
        )
        result = self.registry.execute(call)
        self.assertTrue(result.success)
        self.assertIn("hello test", result.output)

    def test_system_run_powershell_reports_shell_errors(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="command failed"
        )
        with patch("desktop_agent.tools.system.subprocess.run", return_value=completed):
            result = self.registry.execute(
                ToolCall(tool_name="run_powershell", arguments={"command": "broken"})
            )
        self.assertFalse(result.success)
        self.assertEqual(result.metadata["returncode"], 1)
        self.assertIn("command failed", result.error.message)

    def test_system_file_io(self):
        """Test that the agent can read and write files securely."""
        test_path = "test_agent_io.txt"

        # Test Writing
        call_write = ToolCall(
            tool_name="write_file",
            arguments={"path": test_path, "content": "Atlas Agent Test"},
        )
        res_write = self.registry.execute(call_write)
        self.assertTrue(res_write.success)

        # Test Reading
        call_read = ToolCall(tool_name="read_file", arguments={"path": test_path})
        res_read = self.registry.execute(call_read)
        self.assertTrue(res_read.success)
        self.assertEqual(res_read.output, "Atlas Agent Test")

        # Cleanup
        if os.path.exists(test_path):
            os.remove(test_path)

    def test_system_list_processes(self):
        """Test that the agent can query running processes using psutil."""
        call = ToolCall(tool_name="list_processes", arguments={})
        result = self.registry.execute(call)
        self.assertTrue(result.success)
        self.assertIsInstance(result.output, list)
        self.assertGreater(len(result.output), 0)

    def test_physical_keyboard_and_mouse(self):
        """Test PyAutoGUI physical interaction wrappers."""
        # Test Typing
        call_type = ToolCall(
            tool_name="keyboard_type", arguments={"text": "atlas_test"}
        )
        res_type = self.registry.execute(call_type)
        self.assertTrue(res_type.success)

        # Test Shortcuts
        call_shortcut = ToolCall(
            tool_name="keyboard_shortcut", arguments={"keys": ["ctrl", "c"]}
        )
        res_shortcut = self.registry.execute(call_shortcut)
        self.assertTrue(res_shortcut.success)

        # Test Clicking
        call_click = ToolCall(tool_name="mouse_click", arguments={"x": 50, "y": 50})
        res_click = self.registry.execute(call_click)
        self.assertTrue(res_click.success)

    def test_app_launch(self):
        """Test the application launching mechanism using the calculator."""
        call = ToolCall(
            tool_name="launch_application", arguments={"path_or_uri": "calc.exe"}
        )
        result = self.registry.execute(call)
        self.assertTrue(result.success)
        # Give OS time to launch before test exits
        time.sleep(1)


if __name__ == "__main__":
    unittest.main()
