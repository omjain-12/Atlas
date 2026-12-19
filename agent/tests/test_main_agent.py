import base64
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from agent import (
    AgentState,
    AgentStatus,
    AgentType,
    HumanDecision,
    HumanDecisionAction,
    MainAgent,
    TaskStep,
    TaskStepStatus,
)
from agent.llm import MainLLMEngine, MainLLMResponseType
from agent.planner import MainPlanner


class MockMainLLMCalls:
    def __init__(self, responses):
        self.responses = list(responses)
        self.call_count = 0
        self.prompts = []
        self._lock = threading.Lock()

    def __call__(self, prompt: str) -> str:
        with self._lock:
            self.prompts.append(prompt)
            if self.call_count < len(self.responses):
                result = self.responses[self.call_count]
                self.call_count += 1
                return result
        return json.dumps({"error": "no more mock responses"})


def make_plan_response(steps):
    return json.dumps({"steps": steps})


def make_eval_response(
    succeeded=True,
    summary=None,
    rejection_reason="",
    needs_replanning=False,
    replan_reason="",
):
    return json.dumps({
        "step_succeeded": succeeded,
        "summary": summary or ("Step completed successfully" if succeeded else "Step failed"),
        "rejection_reason": rejection_reason,
        "needs_replanning": needs_replanning,
        "replan_reason": replan_reason,
    })


def make_verification_response(achieved=True, evidence=None, unmet=None, answer=""):
    return json.dumps({
        "objective_achieved": achieved,
        "answer": answer,
        "evidence": evidence or ["Task completed"],
        "unmet_conditions": unmet or [],
    })


def make_interpretation_response(intent="NEW_TASK"):
    return json.dumps({
        "intent": intent,
        "updated_objective": "",
        "additional_requirements": [],
        "additional_constraints": [],
    })


class MockBrowserAgent:
    def __init__(self, return_status="COMPLETED", return_summary="Browser task done", handler=None):
        self.return_status = return_status
        self.return_summary = return_summary
        self.handler = handler
        self.calls = []
        self.call_kwargs = []

    def execute_task(self, objective, **kwargs):
        self.calls.append(objective)
        self.call_kwargs.append(kwargs)
        if self.handler:
            return self.handler(objective, kwargs)
        result = MagicMock()
        result.status = MagicMock()
        result.status.value = self.return_status
        result.summary = self.return_summary
        result.answer = None
        result.outcome = None
        result.errors = []
        result.execution_metadata = None
        result.artifacts = []
        return result


class MockDesktopAgent:
    def __init__(self, return_status="COMPLETED", return_summary="Desktop task done", handler=None):
        self.return_status = return_status
        self.return_summary = return_summary
        self.handler = handler
        self.calls = []
        self.call_kwargs = []

    def execute_task(self, objective, **kwargs):
        self.calls.append(objective)
        self.call_kwargs.append(kwargs)
        if self.handler:
            return self.handler(objective, kwargs)
        result = MagicMock()
        result.status = MagicMock()
        result.status.value = self.return_status
        result.summary = self.return_summary
        result.answer = self.return_summary
        result.outcome = None
        result.errors = []
        result.execution_metadata = None
        result.artifacts = []
        return result


class TestMainAgentSingleStep(unittest.TestCase):
    def test_single_browser_step(self):
        original_call = MainLLMEngine.call
        mock_llm = MockMainLLMCalls([
            make_plan_response([{
                "id": "s1",
                "description": "Search for laptops on Amazon",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]),
            make_eval_response(succeeded=True),
            make_verification_response(achieved=True),
        ])
        MainLLMEngine.call = mock_llm
        browser = MockBrowserAgent()
        try:
            agent = MainAgent(browser_agent=browser, desktop_agent=None)
            result = agent.run("Search for laptops on Amazon")
            self.assertEqual(result.status, AgentStatus.COMPLETED)
            self.assertEqual(result.steps_completed, 1)
            self.assertEqual(result.steps_total, 1)
            self.assertEqual(len(browser.calls), 1)
            self.assertIn("Amazon", browser.calls[0])
        finally:
            MainLLMEngine.call = original_call


class TestMainAgentMultiStepDAG(unittest.TestCase):
    def test_dag_execution_order(self):
        original_call = MainLLMEngine.call
        mock_llm = MockMainLLMCalls([
            make_plan_response([
                {
                    "id": "s1",
                    "description": "Search product A",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_gui": True,
                },
                {
                    "id": "s2",
                    "description": "Search product B",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_gui": True,
                },
                {
                    "id": "s3",
                    "description": "Save comparison to file",
                    "agent_type": "DESKTOP",
                    "dependencies": ["s1", "s2"],
                    "requires_gui": True,
                },
            ]),
            make_eval_response(succeeded=True, summary="Product A costs $100"),
            make_eval_response(succeeded=True, summary="Product B costs $120"),
            make_eval_response(succeeded=True, summary="Comparison saved"),
            make_verification_response(achieved=True),
        ])
        MainLLMEngine.call = mock_llm
        browser = MockBrowserAgent()
        desktop = MockDesktopAgent()
        try:
            agent = MainAgent(browser_agent=browser, desktop_agent=desktop)
            result = agent.run("Compare two products and save results")
            self.assertEqual(result.status, AgentStatus.COMPLETED)
            self.assertEqual(result.steps_completed, 3)
            self.assertEqual(len(browser.calls), 2)
            self.assertEqual(len(desktop.calls), 1)
            desktop_instructions = "\n".join(desktop.call_kwargs[0]["instructions"])
            self.assertIn("Product A costs $100", desktop_instructions)
            self.assertIn("Product B costs $120", desktop_instructions)
        finally:
            MainLLMEngine.call = original_call


class TestMainAgentRetryAndCircuitBreaker(unittest.TestCase):
    def test_circuit_breaker_triggers(self):
        original_call = MainLLMEngine.call
        responses = [
            make_plan_response([{
                "id": "s1",
                "description": "Do a thing",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]),
            make_eval_response(succeeded=False),
            make_eval_response(succeeded=False),
            make_eval_response(succeeded=False),
        ]
        for i in range(4):
            responses.append(make_plan_response([{
                "id": f"r{i}",
                "description": f"Retry attempt {i}",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]))
            for _ in range(3):
                responses.append(make_eval_response(succeeded=False))

        MainLLMEngine.call = MockMainLLMCalls(responses)
        try:
            agent = MainAgent(browser_agent=MockBrowserAgent())
            result = agent.run("Do a thing")
            self.assertIn(result.status, (AgentStatus.COMPLETED, AgentStatus.FAILED, AgentStatus.WAITING_FOR_HUMAN))
        finally:
            MainLLMEngine.call = original_call


class TestMainAgentTaskContinuity(unittest.TestCase):
    def test_continuation_message(self):
        original_call = MainLLMEngine.call
        browser = MockBrowserAgent()
        try:
            MainLLMEngine.call = MockMainLLMCalls([
                make_plan_response([{
                    "id": "s1",
                    "description": "Find three laptops",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_gui": True,
                }]),
                make_eval_response(succeeded=True, summary="Found Laptop 1, 2, 3"),
                make_verification_response(achieved=True),
            ])
            agent = MainAgent(browser_agent=browser)
            result1 = agent.run("Find three laptops")
            self.assertEqual(result1.status, AgentStatus.COMPLETED)

            MainLLMEngine.call = MockMainLLMCalls([
                make_interpretation_response(intent="CONTINUATION"),
                make_plan_response([{
                    "id": "s2",
                    "description": "Compare the second and third laptops",
                    "agent_type": "BROWSER",
                    "dependencies": ["s1"],
                    "requires_gui": True,
                }]),
                make_eval_response(succeeded=True, summary="Compared Laptop 2 and 3"),
                make_verification_response(achieved=True),
            ])
            result2 = agent.run("Compare the second and third")
            self.assertEqual(result2.status, AgentStatus.COMPLETED)
            self.assertEqual(result2.steps_completed, 2)
            self.assertEqual(len(agent.get_state().chat_history), 2)
        finally:
            MainLLMEngine.call = original_call


class TestMainAgentNoAgents(unittest.TestCase):
    def test_missing_browser_agent(self):
        original_call = MainLLMEngine.call
        responses = [
            make_plan_response([{
                "id": "s1",
                "description": "Browse web",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]),
        ]
        for i in range(4):
            responses.append(make_plan_response([{
                "id": f"r{i}",
                "description": f"Retry {i}",
                "agent_type": "BROWSER",
                "dependencies": [],
                "requires_gui": True,
            }]))

        MainLLMEngine.call = MockMainLLMCalls(responses)
        try:
            agent = MainAgent(browser_agent=None, desktop_agent=None)
            result = agent.run("Browse web")
            self.assertIn(result.status, (AgentStatus.FAILED, AgentStatus.WAITING_FOR_HUMAN))
        finally:
            MainLLMEngine.call = original_call


class TestPlannerReadySteps(unittest.TestCase):
    def test_ready_steps_with_dependencies(self):
        state = AgentState()
        state.plan = [
            TaskStep(id="s1", description="A", agent_type=AgentType.BROWSER, status=TaskStepStatus.COMPLETED),
            TaskStep(id="s2", description="B", agent_type=AgentType.BROWSER, status=TaskStepStatus.PENDING, dependencies=["s1"]),
            TaskStep(id="s3", description="C", agent_type=AgentType.DESKTOP, status=TaskStepStatus.PENDING, dependencies=["s1", "s2"]),
        ]
        ready = MainPlanner.get_ready_steps(state)
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0].id, "s2")

    def test_all_steps_terminal(self):
        state = AgentState()
        state.plan = [
            TaskStep(id="s1", description="A", status=TaskStepStatus.COMPLETED),
            TaskStep(id="s2", description="B", status=TaskStepStatus.FAILED),
        ]
        self.assertTrue(MainPlanner.all_steps_terminal(state))


class TestWorkerHandoffAndAudit(unittest.TestCase):
    def test_browser_deliverables_extracted_without_collision_and_passed_to_desktop(self):
        original_call = MainLLMEngine.call
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            report_file = tmp_dir / "report.md"
            report_file.write_text("Email 1: Alice - Budget Approved\nEmail 2: Bob - Sync", encoding="utf-8")
            trace_file = tmp_dir / "trace.jsonl"
            trace_file.write_text("", encoding="utf-8")
            obs_file = tmp_dir / "observations.jsonl"
            obs_file.write_text("", encoding="utf-8")

            def browser_handler(objective, kwargs):
                res = MagicMock()
                res.status = MagicMock(value="COMPLETED")
                res.summary = "Saved email summary report."
                res.answer = None
                res.outcome = MagicMock(objective_achieved=True, evidence=["Read 2 emails"], unmet_conditions=[])
                res.errors = []
                res.execution_metadata = None
                a1 = MagicMock(path=str(obs_file), description="Browser run artifact", alias=None)
                a2 = MagicMock(path=str(report_file), description="Browser run artifact", alias=None)
                a3 = MagicMock(path=str(trace_file), description="Browser run artifact", alias=None)
                res.artifacts = [a1, a2, a3]
                return res

            MainLLMEngine.call = MockMainLLMCalls([
                make_plan_response([
                    {
                        "id": "s1",
                        "description": "Extract emails from Gmail",
                        "agent_type": "BROWSER",
                        "dependencies": [],
                        "expected_outcome": "Email summary extracted",
                        "requires_gui": True,
                    },
                    {
                        "id": "s2",
                        "description": "Write email summary in Notepad",
                        "agent_type": "DESKTOP",
                        "dependencies": ["s1"],
                        "expected_outcome": "Saved summary in Notepad",
                        "requires_gui": True,
                    },
                ]),
                make_eval_response(succeeded=True, summary="Extracted 2 emails in report.md"),
                make_eval_response(succeeded=True, summary="Saved in Notepad"),
                make_verification_response(achieved=True, answer="All emails summarized and saved."),
            ])
            browser = MockBrowserAgent(handler=browser_handler)
            desktop = MockDesktopAgent()
            try:
                agent = MainAgent(browser_agent=browser, desktop_agent=desktop)
                result = agent.run("Read emails and save via Notepad")
                self.assertEqual(result.status, AgentStatus.COMPLETED)
                self.assertEqual(result.answer, "All emails summarized and saved.")
                self.assertIn("s1:report", agent.get_state().artifact_registry)
                self.assertNotIn("Browser run artifact", agent.get_state().artifact_registry)
                desktop_instr = "\n".join(desktop.call_kwargs[0]["instructions"])
                self.assertIn("Email 1: Alice - Budget Approved", desktop_instr)
            finally:
                MainLLMEngine.call = original_call

    def test_manager_audit_rejects_shallow_result_and_retries_with_feedback(self):
        original_call = MainLLMEngine.call
        MainLLMEngine.call = MockMainLLMCalls([
            make_plan_response([{
                "id": "s1",
                "description": "Extract 5 emails",
                "agent_type": "BROWSER",
                "dependencies": [],
                "expected_outcome": "All 5 emails with sender and date",
            }]),
            make_eval_response(
                succeeded=False,
                summary="Only 1 email found",
                rejection_reason="Missing 4 remaining emails and dates",
            ),
            make_eval_response(succeeded=True, summary="All 5 emails extracted"),
            make_verification_response(achieved=True),
        ])
        browser = MockBrowserAgent()
        try:
            agent = MainAgent(browser_agent=browser)
            result = agent.run("Extract 5 emails")
            self.assertEqual(result.status, AgentStatus.COMPLETED)
            self.assertEqual(len(browser.calls), 2)
            retry_instr = "\n".join(browser.call_kwargs[1]["instructions"])
            self.assertIn("Missing 4 remaining emails and dates", retry_instr)
        finally:
            MainLLMEngine.call = original_call


class TestParallelAndMutexScheduling(unittest.TestCase):
    def test_parallel_main_steps_run_concurrently_and_browser_steps_serialize(self):
        original_call = MainLLMEngine.call
        active_browser = 0
        max_browser_overlap = 0
        lock = threading.Lock()

        def browser_handler(objective, kwargs):
            nonlocal active_browser, max_browser_overlap
            with lock:
                active_browser += 1
                max_browser_overlap = max(max_browser_overlap, active_browser)
            time.sleep(0.05)
            with lock:
                active_browser -= 1
            res = MagicMock()
            res.status = MagicMock(value="COMPLETED")
            res.summary = f"Done: {objective}"
            res.answer = f"Done: {objective}"
            res.outcome = None
            res.errors = []
            res.execution_metadata = None
            res.artifacts = []
            return res

        def smart_llm(prompt: str) -> str:
            if "planning a multi-agent execution DAG" in prompt:
                return make_plan_response([
                    {"id": "m1", "description": "Synthesize A", "agent_type": "MAIN", "dependencies": [], "requires_gui": False},
                    {"id": "m2", "description": "Synthesize B", "agent_type": "MAIN", "dependencies": [], "requires_gui": False},
                    {"id": "b1", "description": "Browse A", "agent_type": "BROWSER", "dependencies": [], "requires_gui": True},
                    {"id": "b2", "description": "Browse B", "agent_type": "BROWSER", "dependencies": [], "requires_gui": True},
                ])
            if "reasoning/synthesis step" in prompt:
                return json.dumps({"content": "Synthesized output", "summary": "Synthesized"})
            if "Audit whether the delegated sub-task" in prompt:
                return make_eval_response(succeeded=True)
            if "Verify whether the entire user objective" in prompt:
                return make_verification_response(achieved=True)
            return "{}"

        MainLLMEngine.call = smart_llm
        browser = MockBrowserAgent(handler=browser_handler)
        try:
            agent = MainAgent(browser_agent=browser)
            result = agent.run("Run parallel reasoning and browser tasks")
            self.assertEqual(result.status, AgentStatus.COMPLETED)
            self.assertEqual(result.steps_completed, 4)
            self.assertEqual(max_browser_overlap, 1)
        finally:
            MainLLMEngine.call = original_call


class TestHumanInTheLoop(unittest.TestCase):
    def test_reactive_worker_pause_extracts_trace_reason_and_resumes_on_user_reply(self):
        original_call = MainLLMEngine.call
        with tempfile.TemporaryDirectory() as tmp:
            trace_file = Path(tmp) / "trace.jsonl"
            trace_file.write_text(
                json.dumps({
                    "phase": "STATE",
                    "event": "human_intervention",
                    "data": {
                        "status": "WAITING_FOR_HUMAN",
                        "human_intervention": {
                            "reason": "Please log into Gmail in Chrome.",
                            "prompt": "Log into Gmail and confirm when ready.",
                            "context": {"url": "https://mail.google.com", "screenshot_path": "shot.png"},
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )

            attempt = {"count": 0}

            def browser_handler(objective, kwargs):
                attempt["count"] += 1
                res = MagicMock()
                res.outcome = None
                res.errors = []
                res.execution_metadata = None
                res.answer = None
                if attempt["count"] == 1:
                    res.status = MagicMock(value="WAITING_FOR_HUMAN")
                    res.summary = "Task ended with status WAITING_FOR_HUMAN."
                    res.artifacts = [MagicMock(path=str(trace_file), description="Browser run artifact", alias=None)]
                else:
                    res.status = MagicMock(value="COMPLETED")
                    res.summary = "Read 5 emails from inbox."
                    res.artifacts = []
                return res

            def smart_llm(prompt: str) -> str:
                if "planning a multi-agent execution DAG" in prompt:
                    return make_plan_response([
                        {"id": "s1", "description": "Read emails in Gmail", "agent_type": "BROWSER", "dependencies": []},
                        {"id": "s2", "description": "Save summary in Notepad", "agent_type": "DESKTOP", "dependencies": ["s1"]},
                    ])
                if "Interpret the user's reply" in prompt:
                    return json.dumps({"action": "APPROVE", "message": "I have logged into Gmail."})
                if "Audit whether the delegated sub-task" in prompt:
                    return make_eval_response(succeeded=True, summary="Done")
                if "Verify whether the entire user objective" in prompt:
                    return make_verification_response(achieved=True)
                return "{}"

            MainLLMEngine.call = smart_llm
            browser = MockBrowserAgent(handler=browser_handler)
            desktop = MockDesktopAgent()
            try:
                agent = MainAgent(browser_agent=browser, desktop_agent=desktop)
                first = agent.run("Read Gmail and write to Notepad")
                self.assertEqual(first.status, AgentStatus.WAITING_FOR_HUMAN)
                self.assertIsNotNone(first.human_intervention)
                self.assertEqual(first.human_intervention.reason, "Please log into Gmail in Chrome.")
                self.assertEqual(first.human_intervention.context["url"], "https://mail.google.com")

                resumed = agent.run("Done, I logged into Gmail")
                self.assertEqual(resumed.status, AgentStatus.COMPLETED)
                self.assertEqual(resumed.steps_completed, 2)
                self.assertEqual(len(browser.calls), 2)
                self.assertEqual(len(desktop.calls), 1)
                resumed_instr = "\n".join(browser.call_kwargs[1]["instructions"])
                self.assertIn("HUMAN APPROVE RECEIVED", resumed_instr)
                self.assertIn("I have logged into Gmail.", resumed_instr)
            finally:
                MainLLMEngine.call = original_call

    def test_proactive_approval_gate_approve_and_deny(self):
        original_call = MainLLMEngine.call

        def smart_llm(prompt: str) -> str:
            if "planning a multi-agent execution DAG" in prompt:
                return make_plan_response([{
                    "id": "s1",
                    "description": "Send email to client",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_human_approval": True,
                    "approval_prompt": "Allow BrowserAgent to send email to client?",
                }])
            if "Interpret the user's reply" in prompt:
                if "no" in prompt.lower() or "deny" in prompt.lower():
                    return json.dumps({"action": "DENY", "message": "Do not send"})
                return json.dumps({"action": "APPROVE", "message": "Yes, send it"})
            if "revising the remaining execution plan" in prompt:
                return make_plan_response([])
            if "Audit whether the delegated sub-task" in prompt:
                return make_eval_response(succeeded=True)
            if "Verify whether the entire user objective" in prompt:
                return make_verification_response(achieved=True)
            return "{}"

        MainLLMEngine.call = smart_llm
        try:
            # Approval granted via callback
            browser_ok = MockBrowserAgent()
            seen_requests = []

            def approve_cb(req):
                seen_requests.append(req)
                return HumanDecision(approved=True, action=HumanDecisionAction.APPROVE, message="Go ahead")

            agent_ok = MainAgent(browser_agent=browser_ok, human_handler=approve_cb)
            res_ok = agent_ok.run("Send email to client")
            self.assertEqual(res_ok.status, AgentStatus.COMPLETED)
            self.assertEqual(len(seen_requests), 1)
            self.assertEqual(len(browser_ok.calls), 1)
            self.assertIn("HUMAN APPROVE RECEIVED", "\n".join(browser_ok.call_kwargs[0]["instructions"]))

            # Approval denied -> worker is never called
            browser_no = MockBrowserAgent()
            agent_no = MainAgent(browser_agent=browser_no, human_handler=lambda req: "No, do not send")
            res_no = agent_no.run("Send email to client")
            self.assertEqual(res_no.status, AgentStatus.CANCELLED)
            self.assertEqual(len(browser_no.calls), 0)
        finally:
            MainLLMEngine.call = original_call


class TestMainLLMParsing(unittest.TestCase):
    def test_load_json_strips_fences_and_surrounding_prose(self):
        raw = "Sure, here is the plan:\n```json\n{\"steps\": [{\"id\": \"s1\", \"description\": \"Test\", \"agent_type\": \"MAIN\"}]}\n```\nHope that helps."
        parsed = MainLLMEngine.parse_response(raw, MainLLMResponseType.PLAN)
        self.assertFalse(parsed.is_error())
        self.assertEqual(parsed.data["steps"][0]["id"], "s1")


class TestUnifiedTraceViewer(unittest.TestCase):
    def test_unified_trace_merges_main_browser_desktop_and_media(self):
        import agent.tracer as tracer_mod
        from agent.trace_viewer import load_unified_run, main as viewer_main

        original_call = MainLLMEngine.call
        original_runs_root = tracer_mod.DEFAULT_RUNS_ROOT
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tracer_mod.DEFAULT_RUNS_ROOT = tmp_dir / "main-runs"

            browser_dir = tmp_dir / "browser-runs" / "b1"
            (browser_dir / "screenshots").mkdir(parents=True)
            (browser_dir / "retained").mkdir(parents=True)
            b_shot = browser_dir / "screenshots" / "inbox.png"
            b_shot.write_bytes(png_bytes)
            (browser_dir / "retained" / "ret-emails.json").write_text(
                json.dumps({"emails": ["Alice", "Bob"]}), encoding="utf-8"
            )
            b_trace = browser_dir / "trace.jsonl"
            b_trace.write_text(
                "\n".join([
                    json.dumps({
                        "schema_version": 1,
                        "run_id": "b1",
                        "step": 1,
                        "sequence": 1,
                        "timestamp": "2026-12-19T10:00:01+00:00",
                        "phase": "OBSERVATION",
                        "event": "observation_captured",
                        "data": {"url": "https://mail.google.com", "screenshot_path": "screenshots/inbox.png"},
                    }),
                    json.dumps({
                        "schema_version": 1,
                        "run_id": "b1",
                        "step": 1,
                        "sequence": 2,
                        "timestamp": "2026-12-19T10:00:02+00:00",
                        "phase": "TOOL",
                        "event": "tool_call_completed",
                        "data": {"tool_name": "done", "arguments": {"answer": "2 emails read", "evidence_ids": ["e1"]}},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            desktop_dir = tmp_dir / "desktop_agent" / "traces"
            desktop_dir.mkdir(parents=True)
            d_shot = desktop_dir / "notepad.png"
            d_shot.write_bytes(png_bytes)
            d_trace = desktop_dir / "run_d1.jsonl"
            d_trace.write_text(
                json.dumps({
                    "schema_version": 1,
                    "run_id": "d1",
                    "sequence": 1,
                    "timestamp": "2026-12-19T10:00:04+00:00",
                    "phase": "OBSERVATION",
                    "event": "observation_acquired",
                    "data": {"scope": "UI_TREE", "observation": {"screenshot_path": str(d_shot)}},
                }) + "\n",
                encoding="utf-8",
            )

            def browser_handler(objective, kwargs):
                res = MagicMock()
                res.status = MagicMock(value="COMPLETED")
                res.summary = "Read 2 inbox emails."
                res.answer = "1. Alice - Hi\n2. Bob - Sync"
                res.outcome = MagicMock(objective_achieved=True, evidence=["e1"], unmet_conditions=[])
                res.errors = []
                res.execution_metadata = None
                res.artifacts = [MagicMock(path=str(b_trace), description="Browser trace", alias=None)]
                return res

            def desktop_handler(objective, kwargs):
                res = MagicMock()
                res.status = MagicMock(value="COMPLETED")
                res.summary = "Typed email summary into Notepad."
                res.answer = "Typed summary into Notepad."
                res.outcome = MagicMock(objective_achieved=True, evidence=["notepad_ok"], unmet_conditions=[])
                res.errors = []
                res.execution_metadata = MagicMock(
                    trace_path=str(d_trace),
                    total_actions=1,
                    llm_calls=1,
                    total_time_seconds=1.0,
                    replans=0,
                    human_interventions=0,
                )
                res.artifacts = []
                return res

            MainLLMEngine.call = MockMainLLMCalls([
                make_plan_response([
                    {
                        "id": "s1",
                        "description": "Read top emails in Gmail",
                        "agent_type": "BROWSER",
                        "dependencies": [],
                        "instructions": ["Open Gmail"],
                        "constraints": ["Read-only"],
                        "expected_outcome": "2 emails extracted",
                    },
                    {
                        "id": "s2",
                        "description": "Write summary in Notepad",
                        "agent_type": "DESKTOP",
                        "dependencies": ["s1"],
                        "instructions": ["Open Notepad and type summary"],
                        "expected_outcome": "Summary visible in Notepad",
                    },
                ]),
                make_eval_response(succeeded=True, summary="Browser extracted 2 emails"),
                make_eval_response(succeeded=True, summary="Desktop typed summary"),
                make_verification_response(achieved=True, answer="Completed browser + desktop task."),
            ])

            try:
                agent = MainAgent(
                    browser_agent=MockBrowserAgent(handler=browser_handler),
                    desktop_agent=MockDesktopAgent(handler=desktop_handler),
                )
                result = agent.run("Read emails and write to Notepad")
                self.assertEqual(result.status, AgentStatus.COMPLETED)
                self.assertIsNotNone(result.trace_path)
                self.assertIsNotNone(result.trace_html_path)
                self.assertTrue(Path(result.trace_path).is_file())
                html_path = Path(result.trace_html_path)
                self.assertTrue(html_path.is_file())

                unified = load_unified_run(html_path.parent)
                sources = {ev["source_agent"] for ev in unified["events"]}
                self.assertEqual(sources, {"MAIN", "BROWSER", "DESKTOP"})
                self.assertIn("s1/ret-emails", unified["retained"])

                step_map = {s["step_id"]: s for s in unified["steps"]}
                self.assertEqual(step_map["s1"]["agent_type"], "BROWSER")
                self.assertIn("Open Gmail", step_map["s1"]["allotted"]["instructions"])
                self.assertEqual(step_map["s1"]["reply"]["answer"], "1. Alice - Hi\n2. Bob - Sync")
                self.assertEqual(step_map["s1"]["evaluation"]["step_succeeded"], True)
                self.assertEqual(step_map["s2"]["agent_type"], "DESKTOP")
                self.assertIn("Open Notepad and type summary", step_map["s2"]["allotted"]["instructions"])
                self.assertIn("1. Alice - Hi", "\n".join(step_map["s2"]["allotted"]["instructions"]))

                screenshot_urls = [
                    ev["data"].get("screenshot_data_url", "")
                    for ev in unified["events"]
                    if ev["data"].get("screenshot_data_url")
                ]
                self.assertEqual(len(screenshot_urls), 2)
                self.assertTrue(all(u.startswith("data:image/png;base64,") for u in screenshot_urls))

                html_content = html_path.read_text(encoding="utf-8")
                self.assertIn("Atlas Unified Multi-Agent Trace", html_content)
                self.assertIn("Read top emails in Gmail", html_content)

                custom_out = tmp_dir / "custom.html"
                rc = viewer_main([str(html_path.parent), "-o", str(custom_out)])
                self.assertEqual(rc, 0)
                self.assertTrue(custom_out.is_file())
            finally:
                MainLLMEngine.call = original_call
                tracer_mod.DEFAULT_RUNS_ROOT = original_runs_root

    def test_token_keys_not_redacted_while_secrets_are_redacted(self):
        from agent.tracer import _safe_value

        sanitized = _safe_value({
            "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
            "api_key": "sk-live-secret",
            "password": "secret-pw",
            "access_token": "tok-123",
        })
        self.assertEqual(sanitized["usage"]["prompt_tokens"], 100)
        self.assertEqual(sanitized["usage"]["completion_tokens"], 25)
        self.assertEqual(sanitized["usage"]["total_tokens"], 125)
        self.assertEqual(sanitized["api_key"], "<redacted>")
        self.assertEqual(sanitized["password"], "<redacted>")
        self.assertEqual(sanitized["access_token"], "<redacted>")


if __name__ == "__main__":
    unittest.main()
