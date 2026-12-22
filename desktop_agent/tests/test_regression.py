import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import MagicMock
from types import SimpleNamespace
from unittest.mock import patch
from openai import APITimeoutError

from desktop_agent.agent import ResultManager
from desktop_agent.agent import DesktopAgent
from desktop_agent.llm import LLMEngine, LLMResponseType
from desktop_agent.models import (
    AgentStatus, DesktopAgentState, DesktopTask, LocalTrajectory, Milestone, MilestoneStatus,
)
from desktop_agent.verifier import VerificationManager
from desktop_agent.planner import LocalPlanner
from desktop_agent.context import ContextManager
from desktop_agent.tools.system import SystemTools
from desktop_agent.evaluation.evaluator import assess, evaluate_trace
from desktop_agent.executor import ExecutionController, ToolExecutor
from desktop_agent.models import Observation, ObservationScope, UIState, UIElement, ElementRef
from desktop_agent.models import ToolCall, ToolResult, WindowRef, ExecutionError, ErrorType, ToolStatus
from desktop_agent.tools.sync import SyncTools
from desktop_agent.tools.registry import ToolRegistry
from desktop_agent.tools.application import ApplicationTools
from desktop_agent.observer import ObservationManager
from desktop_agent.models import ActionRecord
from desktop_agent.recovery import LoopGuard
from desktop_agent.prompts import SYSTEM_PROMPT, DEFAULT_INSTRUCTIONS, DEFAULT_CONSTRAINTS


class PromptContractTests(unittest.TestCase):
    def test_every_phase_receives_system_defaults_without_extra_calls(self):
        client = MagicMock()
        observation = Observation(scope=ObservationScope.UI_TREE)
        task = DesktopTask(
            objective="Report open windows", instructions=[],
            constraints=["Do not launch applications."],
        )
        snapshot = task.model_dump()
        plan = {"milestones": [{
            "description": "Report windows", "completion_condition": "Window list reported",
        }]}
        complete = {
            "task_complete": True, "answer": "No open windows observed.",
            "evidence": "Current window list is empty.",
            "observation_ids": [observation.observation_id],
        }
        replies = [plan, plan, complete, complete]
        client.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(reply)))])
            for reply in replies
        ]
        with patch.object(LLMEngine, "get_client", return_value=client), patch(
            "desktop_agent.llm.record_event"
        ) as event:
            trajectory = LocalPlanner.create_trajectory(task)
            state = DesktopAgentState(
                task=task, trajectory=trajectory, status=AgentStatus.EXECUTING,
                current_observation=observation, initial_observation=observation,
            )
            self.assertIsNotNone(LocalPlanner.replan(state, "Use available observations"))
            LLMEngine.decide(ContextManager.build(state))
            VerificationManager.check_completion(state)

        self.assertEqual(state.status, AgentStatus.COMPLETED)
        self.assertEqual(client.chat.completions.create.call_count, 4)
        for sent in client.chat.completions.create.call_args_list:
            messages = sent.kwargs["messages"]
            self.assertEqual([message["role"] for message in messages], ["system", "user"])
            self.assertEqual(messages[0]["content"], SYSTEM_PROMPT)
            self.assertIn(task.constraints[0], messages[1]["content"])
            for default in (*DEFAULT_INSTRUCTIONS, *DEFAULT_CONSTRAINTS):
                self.assertEqual(messages[0]["content"].count(default), 1)
                self.assertNotIn(default, messages[1]["content"])
        requests = [call for call in event.call_args_list if call.args[1] == "request_started"]
        self.assertEqual(len(requests), 4)
        self.assertTrue(all(call.kwargs["system_prompt"] == SYSTEM_PROMPT for call in requests))
        self.assertEqual(task.model_dump(), snapshot)
        self.assertIsNone(VerificationManager.required_action_ids(state))

    def test_tool_batch_labels_match_runtime_policy(self):
        registry = ToolRegistry()
        formatted = ContextManager.format_tools(registry)
        for name, expected in (
            ("read_file", ToolRegistry.READ_ONLY),
            ("keyboard_type", ToolRegistry.INPUT_SEQUENCE),
            ("double_click_element", ToolRegistry.SINGLE_ONLY),
            ("run_powershell", ToolRegistry.SINGLE_ONLY),
        ):
            row = next(line for line in formatted.splitlines() if line.startswith(f"- {name}("))
            self.assertEqual(registry.batch_policy(ToolCall(tool_name=name, arguments={})), expected)
            self.assertIn(f"[{expected}]", row)


class VerificationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.observation = Observation(
            scope=ObservationScope.UI_TREE,
            active_window=WindowRef(title="Visual Studio Code", process_name="Code.exe", process_id=4704),
            windows=[WindowRef(title="Visual Studio Code", process_name="Code.exe", process_id=4704)],
        )
        self.step = Milestone(
            description="Inspect the desktop and report open windows",
            completion_condition="Report current windows",
            requires_action=True,
        )
        self.state = DesktopAgentState(
            task=DesktopTask(objective="Inspect the desktop and report the active and open windows"),
            trajectory=LocalTrajectory(objective="Inspect", milestones=[self.step]),
            current_observation=self.observation,
            initial_observation=self.observation,
            status=AgentStatus.EXECUTING,
        )


    def verify(self, response):
        with patch.object(LLMEngine, "call", return_value=json.dumps(response)) as call:
            VerificationManager.check_completion(self.state)
        return call

    def test_window_inspection_can_cite_automatic_observation(self):
        call = self.verify({
            "task_complete": True, "answer": "Active and open window: Visual Studio Code",
            "evidence": "Current desktop lists Visual Studio Code.",
            "observation_ids": [self.observation.observation_id], "action_ids": [],
        })
        self.assertEqual(self.state.status, AgentStatus.COMPLETED)
        self.assertEqual(len(self.state.action_history), 0)
        self.assertIn(self.observation.observation_id, call.call_args.args[0])
        self.assertTrue(ResultManager.build(self.state).outcome.objective_achieved)

    def test_process_inspection_accepts_qwen_evidence_list(self):
        self.state.task.objective = "Inspect running processes and report VS Code's PID"
        action = ToolCall(tool_name="list_processes", arguments={"name": "Code"})
        self.state.action_history.append(ActionRecord(
            milestone_id=self.step.milestone_id, observation=self.observation,
            llm_intent="Inspect processes", tool_call=action,
            tool_result=ToolResult(success=True, output=[{"name": "Code.exe", "pid": 4704}]),
        ))
        self.verify({
            "task_complete": True, "answer": "Code.exe is running with PID 4704.",
            "evidence": ["list_processes returned Code.exe PID 4704.", "The active window corroborates it."],
            "action_ids": [action.call_id],
        })
        self.assertEqual(self.state.status, AgentStatus.COMPLETED)
        self.assertIn("\n", self.state.verification_evidence)
        self.assertIn("4704", ResultManager.build(self.state).answer)

    def test_process_snapshot_does_not_prove_requested_inspection(self):
        self.state.task.objective = "Inspect running processes and report VS Code's PID"
        self.verify({
            "task_complete": True, "answer": "Code.exe PID 4704",
            "evidence": "The window shows Code.exe PID 4704.",
            "observation_ids": [self.observation.observation_id],
        })
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)
        self.assertIn("Perform the requested operation", self.state.verification_feedback)

    def test_csv_type_headers_do_not_turn_export_into_typing_goal(self):
        task = DesktopTask(
            objective="Create a CSV file with SupplierID,Name,City columns",
            instructions=["Do not include type headers."],
            context={"requires_gui": False},
        )
        state = DesktopAgentState(
            task=task,
            trajectory=LocalTrajectory(objective=task.objective, milestones=[Milestone(
                description="Create CSV",
                completion_condition="CSV exists",
                requires_action=True,
            )]),
        )
        action = ToolCall(tool_name="run_powershell", arguments={"command": "Export-Csv"})
        state.action_history.append(ActionRecord(
            milestone_id=state.trajectory.milestones[0].milestone_id,
            observation=self.observation,
            llm_intent="Create CSV",
            tool_call=action,
            tool_result=ToolResult(success=True),
        ))
        self.assertEqual(VerificationManager.required_action_ids(state), {action.call_id})

    def test_planning_timeout_returns_failed_result(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"DESKTOP_AGENT_TRACE_DIR": directory}
        ), patch.object(LLMEngine, "call", side_effect=APITimeoutError(request=MagicMock())):
            result = DesktopAgent.run(DesktopTask(objective="Open an app"))
        self.assertEqual(result.status.value, "FAILED")
        self.assertIn("APITimeoutError", result.summary)

    def test_compact_observation_bounds_long_values(self):
        observation = Observation(scope=ObservationScope.UI_TREE, ui_tree=UIState(tree=[
            UIElement(ref=ElementRef(name="Editor", control_type="DocumentControl"), value="x" * 12000),
            UIElement(ref=ElementRef(name="Continue", control_type="ButtonControl")),
        ]))
        with patch.dict("os.environ", {"DESKTOP_AGENT_UI_FORMAT": "compact"}):
            formatted = ContextManager.format_observation(observation)
        self.assertIn("value truncated", formatted)
        self.assertIn("Continue", formatted)
        self.assertLess(len(formatted), 1000)

    def test_existing_calculator_result_does_not_prove_calculation(self):
        self.state.task.objective = "Use Calculator to compute 13 + 29"
        self.state.task.instructions = ["Clear Calculator and enter the full expression during this run."]
        self.verify({
            "task_complete": True, "answer": "42", "evidence": "Calculator displays 42.",
            "observation_ids": [self.observation.observation_id],
        })
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)

    def test_repeated_invalid_tool_is_rejected_without_dispatch(self):
        invalid = ToolCall(tool_name="double_click_element", arguments={"element_ref": {"name": "file"}})
        self.state.action_history.append(ActionRecord(
            milestone_id=self.step.milestone_id, observation=self.observation,
            llm_intent="Open file", tool_call=invalid,
            tool_result=ToolResult(
                success=False, status=ToolStatus.FAILED,
                error=ExecutionError(type=ErrorType.VALIDATION_ERROR, message="Tool not found"),
            ),
        ))
        with patch.object(ToolExecutor, "execute") as execute:
            ExecutionController._execute_calls(
                self.state, MagicMock(), self.step,
                [ToolCall(tool_name=invalid.tool_name, arguments=invalid.arguments)],
                "Retry",
            )
        execute.assert_not_called()
        self.assertEqual(len(self.state.action_history), 1)
        self.assertIn("Repeated invalid tool", self.state.verification_feedback)

    def test_create_request_protects_populated_document(self):
        self.state.task.objective = "Create a new note containing hello"
        self.state.current_observation.ui_tree = UIState(tree=[UIElement(
            ref=ElementRef(name="Text editor", control_type="DocumentControl"),
            value="Existing note", is_focused=True,
        )])
        with patch.object(ToolExecutor, "execute") as execute:
            ExecutionController._execute_calls(
                self.state, MagicMock(), self.step,
                [ToolCall(tool_name="keyboard_type", arguments={"text": "hello"})],
                "Create note",
            )
        execute.assert_not_called()
        self.assertIn("Create a new document", self.state.verification_feedback)

        self.state.task.objective = "Edit this note to contain hello"
        with patch.object(ToolExecutor, "execute", return_value=ToolResult(success=True)) as execute:
            ExecutionController._execute_calls(
                self.state, MagicMock(), self.step,
                [ToolCall(tool_name="keyboard_type", arguments={"text": "hello"})],
                "Edit note",
            )
        execute.assert_called_once()

    def test_unknown_observation_id_is_rejected(self):
        self.verify({
            "task_complete": True, "answer": "Done", "evidence": "Desktop",
            "observation_ids": ["invented"],
        })
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)
        self.assertIn("observation IDs", self.state.verification_feedback)

    def test_parser_preserves_ids_and_normalizes_evidence(self):
        response = LLMEngine.parse_response(json.dumps({
            "task_complete": True, "answer": "Done", "evidence": [" one ", "", "two"],
            "action_ids": ["call-1"],
        }))
        self.assertEqual(response.type, LLMResponseType.TASK_COMPLETE)
        self.assertEqual(response.evidence, "one\ntwo")
        self.assertEqual(response.action_ids, ["call-1"])

    def test_parser_rejects_bad_evidence_without_coercing_it(self):
        for evidence in ([{"claim": "unsupported"}], 42, {"claim": "unsupported"}):
            with self.subTest(evidence=evidence):
                response = LLMEngine.parse_response(json.dumps({
                    "task_complete": True, "evidence": evidence, "answer": "Done",
                }))
                self.assertEqual(response.type, LLMResponseType.PARSE_ERROR)
                self.assertIn("evidence must be", response.reason)
        self.assertEqual(LLMEngine.parse_response("[]").type, LLMResponseType.PARSE_ERROR)

    def test_repeated_parse_failure_preserves_actual_error(self):
        self.state.task.budget.max_consecutive_failures = 2
        invalid = {"task_complete": True, "answer": "Done", "evidence": {"bad": "value"}}
        self.verify(invalid)
        self.verify(invalid)
        result = ResultManager.build(self.state)
        self.assertEqual(self.state.status, AgentStatus.FAILED)
        self.assertIn("evidence must be", result.summary)
        self.assertIn("evidence must be", result.errors[-1].message)
        self.assertIn("evidence must be", result.outcome.unmet_conditions[0])

    def test_execution_stops_repeating_completion_without_tool_calls(self):
        self.state.task.budget.max_consecutive_failures = 2
        reply = {"task_complete": True, "answer": "Done", "evidence": "Visible"}
        with patch("desktop_agent.executor.ObservationManager"), patch.object(
            LLMEngine, "call", return_value=json.dumps(reply)
        ) as call:
            ExecutionController.run(self.state)
        self.assertEqual(self.state.status, AgentStatus.FAILED)
        self.assertEqual(call.call_count, 4)
        self.assertEqual(self.state.llm_calls, 4)
        self.assertIn("observation ID", call.call_args_list[2].args[0])

    def test_new_tool_call_resets_completion_retry_count(self):
        self.state.task.budget.max_consecutive_failures = 2
        reply = {"milestone_satisfied": False, "evidence": "Need more evidence"}
        self.verify(reply)
        self.state.action_history.append(ActionRecord(
            milestone_id=self.step.milestone_id, observation=self.observation,
            llm_intent="Inspect", tool_call=ToolCall(tool_name="list_processes", arguments={}),
            tool_result=ToolResult(success=True, output=[]),
        ))
        self.verify(reply)
        self.assertEqual(self.state.verification_failures, 1)
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)

    def test_keywords_never_select_vision(self):
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}):
            for description in ("Inspect Visual Studio Code", "Report open windows", "Capture screenshot path"):
                with self.subTest(description=description):
                    self.step.description = description
                    self.state.current_milestone_id = self.step.milestone_id
                    self.assertEqual(
                        ObservationManager().determine_required_scope(self.state), ObservationScope.UI_TREE,
                    )

    def test_screenshot_analysis_is_explicit(self):
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}):
            for analyze in (False, True):
                with self.subTest(analyze=analyze):
                    self.state.vision_active = False
                    tool = ToolCall(tool_name="get_screenshot", arguments={"analyze": analyze})
                    with patch("desktop_agent.executor.ToolExecutor.execute", return_value=ToolResult(
                        success=True, output="screen.png"
                    )):
                        ExecutionController._execute_calls(
                            self.state, MagicMock(), self.step, [tool], "Capture",
                        )
                    self.assertEqual(self.state.vision_active, analyze)

    def test_no_image_sent_without_visual_mode(self):
        self.observation.screenshot_path = "old.png"
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}):
            call = self.verify({
                "task_complete": True, "answer": "VS Code is open", "evidence": "Window list",
                "observation_ids": [self.observation.observation_id],
            })
        self.assertEqual(len(call.call_args.args), 1)


class ReliabilityTests(unittest.TestCase):
    def test_visual_mode_requests_fresh_screenshot(self):
        from desktop_agent.observer import ObservationManager
        state = DesktopAgentState(task=DesktopTask(objective="Inspect"), vision_active=True)
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}):
            self.assertEqual(ObservationManager().determine_required_scope(state), ObservationScope.SCREENSHOT)
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": ""}):
            self.assertEqual(ObservationManager().determine_required_scope(state), ObservationScope.UI_TREE)

    def test_verifier_uses_current_image_after_click(self):
        from desktop_agent.models import ActionRecord
        step = Milestone(description="Inspect", completion_condition="Visible")
        current = Observation(scope=ObservationScope.SCREENSHOT, screenshot_path="new.png")
        state = DesktopAgentState(
            task=DesktopTask(objective="Inspect"),
            trajectory=LocalTrajectory(objective="Inspect", milestones=[step]),
            current_observation=current,
            vision_active=True,
            action_history=[ActionRecord(
                milestone_id=step.milestone_id, observation=current, llm_intent="click",
                tool_call=ToolCall(tool_name="mouse_click", arguments={"x": 1, "y": 1}),
                tool_result=ToolResult(success=True),
            )],
        )
        with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}), patch.object(
            LLMEngine, "call", return_value='{"milestone_satisfied": false, "evidence": "Keep looking"}'
        ) as call:
            VerificationManager.check_completion(state)
        self.assertEqual(call.call_args.args[1], "new.png")

    def test_visual_progress_detects_image_changes(self):
        from desktop_agent.observer import ObservationManager
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "a.png", Path(directory) / "b.png"
            first.write_bytes(b"same")
            second.write_bytes(b"same")
            a = Observation(scope=ObservationScope.SCREENSHOT, screenshot_path=str(first))
            b = Observation(scope=ObservationScope.SCREENSHOT, screenshot_path=str(second))
            self.assertEqual(ObservationManager.fingerprint(a), ObservationManager.fingerprint(b))
            second.write_bytes(b"changed")
            self.assertNotEqual(ObservationManager.fingerprint(a), ObservationManager.fingerprint(b))

    def test_explicit_action_cannot_complete_without_execution(self):
        state = DesktopAgentState(
            task=DesktopTask(objective="Type hello"),
            trajectory=LocalTrajectory(objective="Type", milestones=[
                Milestone(description="Text", completion_condition="hello", requires_action=True)
            ]),
            status=AgentStatus.EXECUTING,
        )
        with patch.object(LLMEngine, "call", return_value=json.dumps({
            "task_complete": True, "answer": "Done", "evidence": "Old title"
        })):
            VerificationManager.check_completion(state)
        self.assertEqual(state.status, AgentStatus.EXECUTING)
        self.assertIsNone(state.answer)

    def test_unique_notepad_inputs(self):
        from desktop_agent.evaluation.tasks import TASKS_BY_ID
        task = TASKS_BY_ID["notepad-type-without-saving"]
        first, second = task.build(), task.build()
        self.assertNotEqual(first.context["text"], second.context["text"])
        self.assertIn(first.context["text"], first.objective)

    def test_tree_reads_nested_values_and_limits_nodes(self):
        from desktop_agent.tools.observation import ObservationTools
        leaf = MagicMock()
        leaf.Name = "Alarm time"
        leaf.ControlTypeName = "EditControl"
        leaf.AutomationId = "time"
        leaf.IsEnabled = True
        leaf.HasKeyboardFocus = False
        leaf.GetValuePattern.return_value.Value = "9:00 PM"
        leaf.GetChildren.return_value = []
        root = MagicMock()
        root.GetChildren.return_value = [leaf, leaf]
        with patch("desktop_agent.tools.observation.auto.GetForegroundControl", return_value=root), patch(
            "desktop_agent.tools.observation.describe_window", return_value=WindowRef(title="Clock")
        ), patch.object(ObservationTools, "list_all_windows", return_value=[]):
            tree = ObservationTools().get_ui_tree(max_nodes=1)
        self.assertEqual(tree.tree[0].value, "9:00 PM")
        self.assertTrue(tree.truncated)

    def test_invalid_wait_is_not_timeout(self):
        result = ToolRegistry().execute(ToolCall(tool_name="wait_until", arguments={
            "condition_type": "window_visible", "target": {"title": "missing"}, "timeout": 0,
        }))
        self.assertEqual(result.status.value, "FAILED")
        self.assertEqual(result.error.type.value, "VALIDATION_ERROR")

    def test_disappearance_does_not_accept_presence(self):
        with patch("desktop_agent.tools.sync.resolve_window", return_value=object()):
            self.assertFalse(SyncTools().wait_until("window_disappears", {"title": "x"}, 0))
            self.assertTrue(SyncTools().wait_until("window_appears", {"title": "x"}, 0))

    def test_lookup_exception_is_not_timeout(self):
        with patch("desktop_agent.tools.sync.resolve_window", side_effect=RuntimeError("UI unavailable")):
            result = ToolRegistry().execute(ToolCall(tool_name="wait_until", arguments={
                "condition_type": "window_appears", "target": {"title": "x"}, "timeout": 0,
            }))
        self.assertEqual(result.status.value, "FAILED")

    def test_enumeration_error_is_not_absence(self):
        with patch("desktop_agent.tools.references.auto.GetRootControl", side_effect=RuntimeError("unavailable")):
            result = ToolRegistry().execute(ToolCall(tool_name="wait_until", arguments={
                "condition_type": "window_disappears", "target": {"title": "x"}, "timeout": 0,
            }))
        self.assertEqual(result.status.value, "FAILED")

    def test_browser_title_cannot_match_application(self):
        windows = [WindowRef(title="Calculator", process_name="msedge.exe")]
        with patch("desktop_agent.tools.observation.ObservationTools.list_all_windows", return_value=windows):
            self.assertIsNone(ApplicationTools._find_window("Calculator"))

    def test_unknown_application_never_uses_shell(self):
        with patch("desktop_agent.tools.application.shutil.which", return_value=None), patch(
            "desktop_agent.tools.application.os.path.isfile", return_value=False
        ), patch("desktop_agent.tools.application.subprocess.Popen") as popen:
            self.assertFalse(ApplicationTools().launch_application("Missing App"))
            popen.assert_not_called()

    def test_fallback_runs_after_direct_failure(self):
        app = ApplicationTools()
        with patch.object(app, "_find_window", return_value=None), patch.object(
            app, "launch_application", return_value=False
        ), patch.object(app, "find_applications", return_value=[{"Name": "Calculator", "AppID": "known!App"}]), patch.object(
            app, "_wait_for_window", return_value=True
        ), patch("desktop_agent.tools.application.subprocess.Popen") as launch:
            self.assertTrue(app.open_application("Calculator").success)
            self.assertFalse(launch.call_args.kwargs["shell"])

    def test_batch_stops_after_failure(self):
        state = DesktopAgentState(task=DesktopTask(objective="Type"), status=AgentStatus.EXECUTING)
        state.current_observation = Observation(scope=ObservationScope.UI_TREE)
        calls = [ToolCall(tool_name="keyboard_type", arguments={"text": c}) for c in ("a", "b")]
        with patch("desktop_agent.executor.ToolExecutor.execute", return_value=ToolResult(success=False)) as execute:
            ExecutionController._execute_calls(state, MagicMock(), Milestone(description="type", completion_condition="text"), calls, "type")
        self.assertEqual(execute.call_count, 1)

    def test_failed_action_id_cannot_verify_completion(self):
        from desktop_agent.models import ActionRecord, ToolStatus
        step = Milestone(description="Type", completion_condition="hello", requires_action=True)
        observation = Observation(scope=ObservationScope.UI_TREE)
        call = ToolCall(tool_name="keyboard_type", arguments={"text": "hello"})
        state = DesktopAgentState(
            task=DesktopTask(objective="Type hello"),
            trajectory=LocalTrajectory(objective="Type", milestones=[step]),
            status=AgentStatus.EXECUTING,
            action_history=[ActionRecord(
                milestone_id=step.milestone_id, observation=observation, llm_intent="type",
                tool_call=call, tool_result=ToolResult(success=False, status=ToolStatus.FAILED),
            )],
        )
        with patch.object(LLMEngine, "call", return_value=json.dumps({
            "task_complete": True, "answer": "Done", "evidence": "Typed", "action_ids": [call.call_id]
        })):
            VerificationManager.check_completion(state)
        self.assertIsNone(state.answer)

    def test_vision_attaches_image_and_selects_configured_model(self):
        client = MagicMock()
        client.chat.completions.create.return_value.choices[0].message.content = "{}"
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "screen.png"
            image.write_bytes(b"image")
            with patch.dict("os.environ", {"DESKTOP_AGENT_VISION_MODEL": "vision-model"}), patch.object(
                LLMEngine, "get_client", return_value=client
            ):
                LLMEngine.call("inspect", str(image))
        sent = client.chat.completions.create.call_args.kwargs
        self.assertEqual(sent["model"], "vision-model")
        self.assertEqual(sent["messages"][0], {"role": "system", "content": SYSTEM_PROMPT})
        self.assertEqual(sent["messages"][1]["role"], "user")
        self.assertEqual(sent["messages"][1]["content"][1]["type"], "image_url")


class EvaluationTests(unittest.TestCase):
    def test_open_clock_is_partial(self):
        obs = {"active_window": {"title": "Clock"}}
        self.assertEqual(assess("open-clock-alarm", obs, [], "")[0], "PARTIAL")

    def test_search_requires_evidence(self):
        obs = {"active_window": {"title": "Calculator"}}
        self.assertEqual(assess("calculator-search-fallback", obs, [], "")[0], "INCONCLUSIVE")
        self.assertEqual(assess("calculator-search-fallback", obs, [], "", True)[0], "PASS")

    def test_window_report_accepts_unique_application_name(self):
        window = {"title": "Atlas - Antigravity IDE - trace_viewer.py", "process_name": "Antigravity IDE.exe"}
        active = {"title": "Editor"}
        obs = {"active_window": active, "windows": [window, active]}
        answer = "Active window Editor. Open windows Editor and Antigravity IDE."
        self.assertEqual(assess("observe-open-windows", obs, [], answer)[0], "PASS")

    def test_model_answer_must_match_source(self):
        read = dict(success=True, tool_name="read_file", args={"path": "desktop_agent/models.py"},
                    output="class Task(BaseModel): pass")
        self.assertEqual(assess("read-project-models", {}, [read], "Invented")[0], "FAIL")
        self.assertEqual(assess("read-project-models", {}, [read], "Task")[0], "PASS")

    def test_wait_requires_elapsed_time(self):
        args = dict(condition_type="window_appears", timeout=3,
                    target={"title": "Desktop Agent Window That Does Not Exist"})
        wait = dict(success=False, tool_name="wait_until", args=args, status="TIMED_OUT", seconds=0)
        self.assertEqual(assess("wait-for-missing-window", {}, [wait], "Timed out")[0], "FAIL")
        wait["seconds"] = 3
        self.assertEqual(assess("wait-for-missing-window", {}, [wait], "Timed out")[0], "PASS")

    def test_missing_trace_is_inconclusive(self):
        self.assertEqual(evaluate_trace("unknown", None, "COMPLETED")["classification"], "INCONCLUSIVE")

    def test_status_disagreements(self):
        obs = {"active_window": {"title": "Calculator"}}
        events = [
            {"event": "observation_acquired", "data": {"observation": obs}},
            {"event": "task_finished", "data": {"answer": "Calculator is open"}},
        ]
        trace = "\n".join(map(json.dumps, events))
        with patch("pathlib.Path.is_file", return_value=True), patch(
            "pathlib.Path.open", unittest.mock.mock_open(read_data=trace)
        ):
            success = evaluate_trace("launch-calculator", "trace", "FAILED")
            failure = evaluate_trace("wait-for-missing-window", "trace", "COMPLETED")
        self.assertEqual(success["classification"], "FALSE_FAILURE")
        self.assertEqual(failure["classification"], "FALSE_SUCCESS")


class BatchPolicyTests(unittest.TestCase):
    def setUp(self):
        self.step = Milestone(description="Inspect", completion_condition="Report results")
        self.state = DesktopAgentState(
            task=DesktopTask(objective="Inspect the desktop"),
            trajectory=LocalTrajectory(objective="Inspect", milestones=[self.step]),
            current_observation=Observation(
                scope=ObservationScope.UI_TREE,
                active_window=WindowRef(hwnd=100, title="Terminal"),
            ),
            status=AgentStatus.EXECUTING,
        )

    def execute(self, calls, results, manager=None):
        manager = manager or MagicMock()
        with patch.object(ToolExecutor, "execute", side_effect=results) as execute:
            ExecutionController._execute_calls(self.state, manager, self.step, calls, "Inspect")
        return execute

    def test_read_only_batch_continues_after_independent_failure(self):
        calls = [
            ToolCall(tool_name="run_powershell", arguments={"command": "Get-Process"}),
            ToolCall(tool_name="run_powershell", arguments={"command": "Get-Date"}),
        ]
        execute = self.execute(
            calls,
            [ToolResult(success=False), ToolResult(success=True, output="date")],
        )
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(len(self.state.action_history), 2)

    def test_state_changing_batch_is_rejected(self):
        calls = [
            ToolCall(tool_name="run_powershell", arguments={"command": "Set-ItemProperty -Path HKCU:\\Demo"}),
            ToolCall(tool_name="list_processes", arguments={}),
        ]
        execute = self.execute(calls, [ToolResult(success=True)])
        execute.assert_not_called()
        self.assertIn("State-changing", self.state.verification_feedback)

    def test_screenshot_must_be_last_in_read_only_batch(self):
        calls = [
            ToolCall(tool_name="get_screenshot", arguments={}),
            ToolCall(tool_name="list_processes", arguments={}),
        ]
        execute = self.execute(calls, [ToolResult(success=True)])
        execute.assert_not_called()
        self.assertIn("get_screenshot must be the final", self.state.verification_feedback)

    def test_input_batch_stops_when_active_window_changes(self):
        calls = [
            ToolCall(tool_name="keyboard_type", arguments={"text": "a"}),
            ToolCall(tool_name="keyboard_type", arguments={"text": "b"}),
        ]

        def refresh(state, _scope):
            state.current_observation.active_window = WindowRef(hwnd=200, title="Other")

        manager = MagicMock()
        manager.refresh_if_stale.side_effect = refresh
        execute = self.execute(
            calls,
            [ToolResult(success=True), ToolResult(success=True)],
            manager,
        )
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(len(self.state.action_history), 1)


class ContextTests(unittest.TestCase):
    def test_file_offset_and_continuation(self):
        tools = SystemTools()
        self.assertEqual(tools.read_file(__file__, 7, 4), "json")
        record = SimpleNamespace(
            tool_call=SimpleNamespace(tool_name="read_file", arguments={"offset": 100}),
            tool_result=SimpleNamespace(output="x" * 17000),
        )
        self.assertIn("offset=16100", ContextManager.format_output(record))

    def test_process_filter(self):
        processes = [SimpleNamespace(info={"name": name}) for name in ("Code.exe", "other.exe")]
        with patch("desktop_agent.tools.system.psutil.process_iter", return_value=processes):
            self.assertEqual(SystemTools().list_processes("code"), [{"name": "Code.exe"}])

    def test_context_preserves_unique_earlier_evidence(self):
        observation = Observation(scope=ObservationScope.UI_TREE)
        state = DesktopAgentState(
            task=DesktopTask(objective="Complete a state change"),
            current_observation=observation,
        )
        state.action_history.append(ActionRecord(
            milestone_id="milestone",
            observation=observation,
            llm_intent="Apply target",
            tool_call=ToolCall(tool_name="run_powershell", arguments={"command": "set-target"}),
            tool_result=ToolResult(success=True, output="target applied"),
        ))
        for index in range(5):
            state.action_history.append(ActionRecord(
                milestone_id="milestone",
                observation=observation,
                llm_intent="Check state",
                tool_call=ToolCall(tool_name="run_powershell", arguments={"command": f"check-{index}"}),
                tool_result=ToolResult(success=True, output=f"state {index}"),
            ))

        self.assertIn("target applied", ContextManager.format_evidence(state))


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.step = Milestone(description="Calculate", completion_condition="Result visible")
        self.state = DesktopAgentState(
            task=DesktopTask(objective="Report the Calculator display"),
            trajectory=LocalTrajectory(objective="Calculate", milestones=[self.step]),
            status=AgentStatus.EXECUTING,
        )

    def check(self, **response):
        with patch.object(LLMEngine, "call", return_value=json.dumps(response)):
            VerificationManager.check_completion(self.state)

    def test_verified_answer_supersedes_pending_step(self):
        self.check(task_complete=True, answer="4", evidence="Display shows 4")
        result = ResultManager.build(self.state)
        self.assertTrue(result.outcome.objective_achieved)
        self.assertEqual(result.answer, "4")
        self.assertEqual(self.step.status, MilestoneStatus.SKIPPED)

    def test_initial_scan_rejection_continues_execution(self):
        self.step.status = MilestoneStatus.SKIPPED
        self.state.current_observation = Observation(scope=ObservationScope.UI_TREE)
        responses = [
            {"milestone_satisfied": False, "evidence": "Check the display"},
            {"task_complete": True, "answer": "4", "evidence": "Display"},
            {"task_complete": True, "answer": "2 + 2 = 4", "evidence": "Display"},
        ]
        with patch("desktop_agent.executor.ObservationManager"), patch.object(
            LLMEngine, "call", side_effect=map(json.dumps, responses)
        ) as call:
            ExecutionController.run(self.state)
        self.assertIn("Check the display", call.call_args_list[1].args[0])
        self.assertEqual(ResultManager.build(self.state).answer, "2 + 2 = 4")

    def test_missing_evidence_reopens_finished_plan(self):
        self.step.status = MilestoneStatus.SKIPPED
        self.check(task_complete=True, answer="4")
        self.assertEqual(self.step.status, MilestoneStatus.ACTIVE)
        self.assertEqual(self.state.status, AgentStatus.EXECUTING)
        self.assertFalse(ResultManager.build(self.state).outcome.objective_achieved)

    def test_single_outcome_preserves_instructions(self):
        self.state.task.instructions = ["Monitor for three seconds"]
        plan = {"milestones": [{"description": "Report absence", "completion_condition": "Timed out"}]}
        with patch.object(LLMEngine, "call", return_value=json.dumps(plan)) as call:
            trajectory = LocalPlanner.create_trajectory(self.state.task)
        self.assertEqual(len(trajectory.milestones), 1)
        self.assertIn("Monitor for three seconds", call.call_args.args[0])


class LoopGuardRegressionTests(unittest.TestCase):
    def setUp(self):
        self.state = DesktopAgentState(
            task=DesktopTask(objective="Search for files"),
            current_observation=Observation(scope=ObservationScope.UI_TREE),
            no_progress_steps=2,
            total_actions=3,
        )
        self.manager = ObservationManager()
        self.manager.current_observation = self.state.current_observation
        self.manager.is_stale = True

    def test_new_system_output_counts_as_progress_without_ui_change(self):
        call = ToolCall(tool_name="run_powershell", arguments={"command": "search-a"})
        result = ToolResult(success=True, output="found folder A")
        LoopGuard.record_tool_progress(self.state, call, result)
        with patch.object(self.manager, "acquire", return_value=self.state.current_observation):
            self.manager.refresh_if_stale(self.state)
        self.assertEqual(self.state.no_progress_steps, 0)
        self.assertFalse(self.state.tool_progress)
        self.assertIsNone(LoopGuard.detect_no_progress(self.state))

    def test_repeated_system_result_counts_as_no_progress(self):
        call = ToolCall(tool_name="run_powershell", arguments={"command": "search-a"})
        result = ToolResult(success=True, output="no matches")
        LoopGuard.record_tool_progress(self.state, call, result)
        with patch.object(self.manager, "acquire", return_value=self.state.current_observation):
            self.manager.refresh_if_stale(self.state)
        self.state.no_progress_steps = 3
        LoopGuard.record_tool_progress(self.state, call, result)
        self.assertFalse(self.state.tool_progress)
        self.assertEqual(
            LoopGuard.detect_no_progress(self.state),
            "No new desktop state or tool evidence after repeated actions",
        )

    def test_different_system_commands_reset_stagnation(self):
        for command in ("search-desktop", "search-pictures", "search-downloads"):
            call = ToolCall(tool_name="run_powershell", arguments={"command": command})
            LoopGuard.record_tool_progress(
                self.state, call, ToolResult(success=True, output="no matches")
            )
            self.assertTrue(self.state.tool_progress)
            self.state.no_progress_steps = 3

    def test_repeated_successful_read_does_not_trigger_recovery(self):
        call = ToolCall(
            tool_name="run_powershell",
            arguments={"command": "Get-ItemProperty -Path 'HKCU:\\Control Panel\\Desktop'"},
        )
        result = ToolResult(success=True, output="wallpaper.jpg")
        for _ in range(3):
            LoopGuard.record_tool_progress(self.state, call, result)
            self.state.action_history.append(ActionRecord(
                milestone_id="milestone",
                observation=self.state.current_observation,
                llm_intent="Verify state",
                tool_call=call,
                tool_result=result,
            ))
            self.state.total_actions += 1

        self.state.no_progress_steps = 3
        self.assertTrue(self.state.last_action_read_only)
        self.assertIsNone(LoopGuard.detect_loop(self.state.action_history))
        self.assertIsNone(LoopGuard.detect_no_progress(self.state))
