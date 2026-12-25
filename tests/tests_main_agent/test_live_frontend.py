import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time
from unittest.mock import patch
from urllib.parse import quote
from urllib.request import Request, urlopen

from agent import HumanInterventionKind, HumanInterventionRequest, MainAgent
from agent.llm import MainLLMEngine
from agent.live_frontend import LiveRunManager, create_server
from browser_agent.trace_viewer import trace_run as browser_trace_run
from desktop_agent.tracer import trace_task as desktop_trace_task


def _http_json(url: str, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_live_frontend_streams_parallel_workers_hitl_and_artifacts(tmp_path):
    saw_parallel = []
    screenshot_file = tmp_path / "shot.png"
    screenshot_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    barrier = threading.Barrier(2, timeout=5)

    class ParallelBrowserWorker:
        def execute_task(self, objective, **kwargs):
            with browser_trace_run("b-task-1", objective, tmp_path / "browser-run") as rec:
                rec.emit(
                    "OBSERVATION",
                    "observation_captured",
                    url="https://example.com",
                    title="Example",
                    page_capability="normal_dom",
                    page_text="Example body text",
                    screenshot_path=str(screenshot_file),
                )
                rec.emit(
                    "LLM",
                    "request_started",
                    model="test-browser-model",
                    messages=[{"role": "user", "content": "Inspect page"}],
                    total_prompt_chars=12,
                )
                rec.emit(
                    "LLM",
                    "response_received",
                    model="test-browser-model",
                    duration_ms=42.0,
                    raw='{"actions":[{"name":"done","parameters":{"answer":"OK"}}]}',
                    usage={"prompt_tokens": 100, "cached_tokens": 50, "completion_tokens": 20},
                )
                barrier.wait()
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Browser fetched Example",
                answer="Example OK",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    class ParallelDesktopWorker:
        def execute_task(self, objective, **kwargs):
            with desktop_trace_task("d-task-1", objective) as rec:
                rec.emit(
                    "OBSERVATION",
                    "observation_acquired",
                    scope="window_list",
                    observation={"scope": "window_list", "active_window": {"title": "PowerShell"}},
                )
                rec.emit(
                    "TOOL",
                    "tool_call_completed",
                    tool_name="run_powershell",
                    success=True,
                    output="created folder",
                    elapsed_seconds=0.1,
                )
                barrier.wait()
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Desktop folder created",
                answer="Created",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    llm_responses = iter([
        json.dumps({
            "steps": [
                {
                    "id": "s1",
                    "description": "Open example page",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_gui": True,
                },
                {
                    "id": "s2",
                    "description": "Create Desktop folder via PowerShell",
                    "agent_type": "DESKTOP",
                    "dependencies": [],
                    "requires_gui": False,
                },
            ]
        }),
        json.dumps({"step_succeeded": True, "summary": "Browser OK", "rejection_reason": "", "needs_replanning": False}),
        json.dumps({"step_succeeded": True, "summary": "Desktop OK", "rejection_reason": "", "needs_replanning": False}),
        json.dumps({"objective_achieved": True, "answer": "Both parallel branches succeeded", "evidence": ["s1", "s2"], "unmet_conditions": []}),
    ])

    class HITLEnabledBrowser(ParallelBrowserWorker):
        pass

    def agent_factory(human_handler):
        class WrappingMain(MainAgent):
            def run(self, user_message: str):
                # Also verify interactive HITL handler works cleanly during live runs
                reply = human_handler(
                    HumanInterventionRequest(
                        source_agent="MAIN",
                        kind=HumanInterventionKind.ACTION_REQUIRED,
                        reason="Confirm live run",
                        prompt="Proceed?",
                    )
                )
                assert "Approve" in reply or reply
                return super().run(user_message)

        return WrappingMain(
            browser_agent=HITLEnabledBrowser(),
            desktop_agent=ParallelDesktopWorker(),
            human_handler=human_handler,
        )

    manager = LiveRunManager(agent_factory=agent_factory)
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        # HTML serves cleanly
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Atlas Live Test Console" in html

        # Open SSE stream on /api/events to verify live wire delivery and parallel state transitions
        sse_events = []
        sse_stop = threading.Event()
        sse_resp = urlopen(f"http://127.0.0.1:{port}/api/events?after=0", timeout=10)

        def _read_sse():
            try:
                while not sse_stop.is_set():
                    raw_line = sse_resp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("data: "):
                        sse_events.append(json.loads(line[6:]))
            except Exception:
                pass

        sse_thread = threading.Thread(target=_read_sse, daemon=True)
        sse_thread.start()

        # Start run asynchronously via POST /api/run
        with patch.object(MainLLMEngine, "call", side_effect=lambda *a, **kw: next(llm_responses)), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "main-runs"
        ), patch.dict("os.environ", {"DESKTOP_AGENT_TRACE_DIR": str(tmp_path / "desk-traces")}):
            status_code, started = _http_json(
                f"http://127.0.0.1:{port}/api/run",
                {"objective": "Run parallel browser and powershell steps"},
            )
            assert status_code == 200
            assert started["started"] is True

            # Wait for pending HITL prompt and resolve it via /api/hitl
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if st["snapshot"]["pending_hitl"] is not None or not st["snapshot"]["running"]:
                    break
                time.sleep(0.05)
            assert st["snapshot"]["pending_hitl"] is not None, st["snapshot"]

            code, hitl_res = _http_json(
                f"http://127.0.0.1:{port}/api/hitl",
                {"reply": "Approve and run"},
            )
            assert code == 200 and hitl_res["accepted"] is True

            # Poll until run finishes
            deadline = time.time() + 10.0
            final_state = None
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if not st["snapshot"]["running"] and st["snapshot"]["status"] == "COMPLETED":
                    final_state = st
                    break
                time.sleep(0.05)

            sse_stop.set()
            try:
                sse_resp.close()
            except Exception:
                pass
            sse_thread.join(timeout=2)

            assert final_state is not None
            assert any(
                (msg.get("snapshot") or {}).get("parallel_active") for msg in sse_events
            ), f"Expected parallel_active=True in live SSE stream; got types={[m.get('type') for m in sse_events]}"
            snap = final_state["snapshot"]
            events = final_state["events"]

            channel_ids = [ch["id"] for ch in snap["channels"]]
            assert channel_ids[0] == "main"
            assert "step:s1" in channel_ids
            assert "step:s2" in channel_ids

            # Main tab has MainAgent prompts/responses/dispatch; step tabs have worker observations/tools/LLM
            main_events = [ev for ev in events if ev["channel_id"] == "main"]
            s1_events = [ev for ev in events if ev["channel_id"] == "step:s1"]
            s2_events = [ev for ev in events if ev["channel_id"] == "step:s2"]

            assert any(ev["phase"] == "PLANNING" and ev["event"] == "plan_created" for ev in main_events)
            assert any(ev["phase"] == "OBSERVATION" and ev["source"] == "BROWSER" for ev in s1_events)
            assert any(ev["phase"] == "LLM" and ev["event"] == "response_received" for ev in s1_events)
            assert any(ev["phase"] == "OBSERVATION" and ev["source"] == "DESKTOP" for ev in s2_events)
            assert any(ev["phase"] == "TOOL" and ev["event"] == "tool_call_completed" for ev in s2_events)

            # Screenshot path registered from browser observation is safely downloadable
            encoded_shot = quote(str(screenshot_file), safe="")
            with urlopen(f"http://127.0.0.1:{port}/api/artifact?path={encoded_shot}", timeout=5) as img_resp:
                assert img_resp.status == 200
                assert img_resp.read().startswith(b"\x89PNG")

            # Reset session clears live channels back to MainAgent only
            reset_code, reset_snap = _http_json(f"http://127.0.0.1:{port}/api/reset", {})
            assert reset_code == 200
            assert [c["id"] for c in reset_snap["channels"]] == ["main"]
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_live_frontend_restart_endpoint_and_button():
    restarts = []
    manager = LiveRunManager(agent_factory=lambda _h: None, attach_tracers=False)
    server, _ = create_server(
        host="127.0.0.1",
        port=0,
        manager=manager,
        boot_id="boot-test-1",
        on_restart=lambda force: restarts.append(force),
    )
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert 'id="restartBtn"' in html
            assert "Restart Server" in html

        code, state = _http_json(f"http://127.0.0.1:{port}/api/state?after=0")
        assert code == 200
        assert state["boot_id"] == "boot-test-1"

        # Refuse non-forced restart while running.
        manager._running = True
        try:
            _http_json(f"http://127.0.0.1:{port}/api/restart", {})
            raise AssertionError("Expected 409 Conflict when running without force")
        except Exception as exc:
            assert getattr(exc, "code", None) == 409
        assert restarts == []

        # Allow forced restart while running.
        code, res = _http_json(f"http://127.0.0.1:{port}/api/restart", {"force": True})
        assert code == 200
        assert res["restarting"] is True
        assert res["boot_id"] == "boot-test-1"
        assert restarts == [True]

        # Allow normal restart when idle.
        manager._running = False
        code, res = _http_json(f"http://127.0.0.1:{port}/api/restart", {})
        assert code == 200
        assert res["restarting"] is True
        assert restarts == [True, False]
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_live_frontend_restart_not_enabled():
    manager = LiveRunManager(agent_factory=lambda _h: None, attach_tracers=False)
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        try:
            _http_json(f"http://127.0.0.1:{port}/api/restart", {})
            raise AssertionError("Expected 501 Not Implemented when restart disabled")
        except Exception as exc:
            assert getattr(exc, "code", None) == 501
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_live_frontend_stop_cancels_active_run(tmp_path):
    from capabilities.cancellation import get_cancel_event, wait_future_cancellable
    from concurrent.futures import ThreadPoolExecutor

    started_evt = threading.Event()
    worker_cancelled = threading.Event()

    class BlockingDesktopWorker:
        def execute_task(self, objective, **kwargs):
            started_evt.set()
            evt = get_cancel_event()
            assert evt is not None, "Expected cancel_event propagated to worker thread"
            with ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(time.sleep, 10.0)
                try:
                    wait_future_cancellable(fut, timeout=10.0, poll_interval=0.05)
                finally:
                    ex.shutdown(wait=False, cancel_futures=True)
                    if evt.is_set():
                        worker_cancelled.set()
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Should not complete",
                answer="",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    llm_responses = iter([
        json.dumps({
            "steps": [
                {
                    "id": "s1",
                    "description": "Long desktop step",
                    "agent_type": "DESKTOP",
                    "dependencies": [],
                    "requires_gui": False,
                },
            ]
        }),
    ])

    manager = LiveRunManager(
        agent_factory=lambda h: MainAgent(desktop_agent=BlockingDesktopWorker(), human_handler=h),
        attach_tracers=False,
    )
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert 'id="stopBtn"' in html
            assert "Stop Run" in html

        # Stopping while idle returns 409.
        try:
            _http_json(f"http://127.0.0.1:{port}/api/stop", {})
            raise AssertionError("Expected 409 when stopping idle server")
        except Exception as exc:
            assert getattr(exc, "code", None) == 409

        with patch.object(MainLLMEngine, "call", side_effect=lambda *a, **kw: next(llm_responses)), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "main-runs"
        ):
            code, res = _http_json(
                f"http://127.0.0.1:{port}/api/run",
                {"objective": "Run a slow task"},
            )
            assert code == 200 and res["started"] is True
            assert started_evt.wait(timeout=5.0), "Worker did not start in time"

            t0 = time.monotonic()
            stop_code, stop_res = _http_json(f"http://127.0.0.1:{port}/api/stop", {})
            assert stop_code == 200
            assert stop_res["stopping"] is True

            deadline = time.time() + 5.0
            final_snap = None
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state?after=0")
                if not st["snapshot"]["running"]:
                    final_snap = st["snapshot"]
                    break
                time.sleep(0.05)

            elapsed = time.monotonic() - t0
            assert final_snap is not None, "Run did not stop within 5 seconds"
            assert final_snap["status"] == "CANCELLED"
            assert worker_cancelled.wait(timeout=2.0), "Worker did not observe cancel_event"
            assert elapsed < 3.0
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_run_powershell_respects_cancel_event():
    from capabilities.cancellation import bind_cancel_event
    from desktop_agent.tools.system import SystemTools

    evt = threading.Event()
    timer = threading.Timer(0.4, evt.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with bind_cancel_event(evt):
            res = SystemTools().run_powershell("Start-Sleep -Seconds 15")
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert res.success is False
    assert res.metadata.get("cancelled") is True
    assert elapsed < 4.0


def test_live_frontend_keeps_hitl_across_reprompt_and_second_run_in_same_session(tmp_path):
    class SimpleBrowser:
        def execute_task(self, objective, **kwargs):
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary=f"Done: {objective}",
                answer=f"Answer: {objective}",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    seen_prompts = []

    def fake_llm(prompt: str, *args, **kwargs) -> str:
        seen_prompts.append(prompt)
        if "Interpret the user's reply" in prompt:
            if "whats up" in prompt.lower():
                return json.dumps({"action": "PROGRESS_QUERY", "message": "User asked status"})
            return json.dumps({"action": "APPROVE", "message": "Proceed"})
        if "Determine how a new user message relates" in prompt:
            return json.dumps({"intent": "CONTINUATION", "updated_objective": "", "additional_requirements": [], "additional_constraints": []})
        if "planning a multi-agent execution DAG" in prompt:
            return json.dumps({
                "steps": [{
                    "id": "s1",
                    "description": "Prepare draft",
                    "agent_type": "BROWSER",
                    "dependencies": [],
                    "requires_human_approval": True,
                    "approval_prompt": "Approve Turn 1 draft?",
                }]
            })
        if "extending an existing task" in prompt:
            return json.dumps({
                "steps": [{
                    "id": "s2",
                    "description": "Send message in Turn 2",
                    "agent_type": "BROWSER",
                    "dependencies": ["s1"],
                    "requires_human_approval": True,
                    "approval_prompt": "Approve Turn 2 send?",
                }]
            })
        if "Audit whether the delegated sub-task" in prompt:
            return json.dumps({"step_succeeded": True, "summary": "Step OK", "rejection_reason": "", "needs_replanning": False})
        if "Verify whether the entire user objective" in prompt:
            return json.dumps({"objective_achieved": True, "answer": "All done", "evidence": ["ok"], "unmet_conditions": []})
        return "{}"

    manager = LiveRunManager(
        agent_factory=lambda h: MainAgent(browser_agent=SimpleBrowser(), human_handler=h),
        attach_tracers=False,
    )
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with patch.object(MainLLMEngine, "call", side_effect=fake_llm), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "main-runs"
        ):
            code, _ = _http_json(f"http://127.0.0.1:{port}/api/run", {"objective": "Prepare draft"})
            assert code == 200

            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if st["snapshot"]["pending_hitl"] is not None:
                    break
                time.sleep(0.03)
            assert st["snapshot"]["pending_hitl"] is not None

            # Status reply inside HITL banner must re-open HITL prompt rather than stranding WAITING_FOR_HUMAN.
            _http_json(f"http://127.0.0.1:{port}/api/hitl", {"reply": "Nothing, whats up"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if st["snapshot"]["pending_hitl"] is not None and "Please approve" in st["snapshot"]["pending_hitl"]["prompt"]:
                    break
                time.sleep(0.03)
            assert st["snapshot"]["pending_hitl"] is not None

            _http_json(f"http://127.0.0.1:{port}/api/hitl", {"reply": "Yes, approve"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if not st["snapshot"]["running"]:
                    break
                time.sleep(0.03)
            assert st["snapshot"]["status"] == "COMPLETED"

            # Second message in the same session must still trigger HITL #2 cleanly.
            _http_json(f"http://127.0.0.1:{port}/api/run", {"objective": "Now send it"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if st["snapshot"]["pending_hitl"] is not None or not st["snapshot"]["running"]:
                    break
                time.sleep(0.03)
            assert st["snapshot"]["pending_hitl"] is not None
            assert "Turn 2" in st["snapshot"]["pending_hitl"]["prompt"]

            _http_json(f"http://127.0.0.1:{port}/api/hitl", {"reply": "Approve Turn 2"})
            deadline = time.time() + 5.0
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
                if not st["snapshot"]["running"]:
                    break
                time.sleep(0.03)
            assert st["snapshot"]["status"] == "COMPLETED"
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_live_frontend_headless_waiting_result_surfaces_hitl_and_resumes(tmp_path):
    class TwoStageAgent:
        def __init__(self, human_handler):
            self.calls = 0

        def reset_cancel(self):
            return None

        def run(self, msg: str):
            self.calls += 1
            from agent import MainTaskResult

            if self.calls == 1:
                return MainTaskResult(
                    session_id="sess-headless-1",
                    status="WAITING_FOR_HUMAN",
                    summary="Waiting for choice",
                    answer="",
                    objective=msg,
                    human_intervention=HumanInterventionRequest(
                        source_agent="MAIN",
                        kind=HumanInterventionKind.INPUT_REQUIRED,
                        reason="Need choice",
                        prompt="Choose option A or B",
                    ),
                )
            return MainTaskResult(
                session_id="sess-headless-1",
                status="COMPLETED",
                summary="Done with " + msg,
                answer=msg,
                objective=msg,
            )

    manager = LiveRunManager(agent_factory=TwoStageAgent, attach_tracers=False)
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        _http_json(f"http://127.0.0.1:{port}/api/run", {"objective": "Start ambiguous task"})
        deadline = time.time() + 5.0
        while time.time() < deadline:
            _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
            if not st["snapshot"]["running"]:
                break
            time.sleep(0.03)
        assert st["snapshot"]["status"] == "WAITING_FOR_HUMAN"
        assert st["snapshot"]["pending_hitl"] is not None
        assert st["snapshot"]["pending_hitl"]["prompt"] == "Choose option A or B"

        code, res = _http_json(f"http://127.0.0.1:{port}/api/hitl", {"reply": "Option A"})
        assert code == 200 and res["accepted"] is True

        deadline = time.time() + 5.0
        while time.time() < deadline:
            _, st = _http_json(f"http://127.0.0.1:{port}/api/state")
            if not st["snapshot"]["running"] and st["snapshot"]["status"] == "COMPLETED":
                break
            time.sleep(0.03)
        assert st["snapshot"]["status"] == "COMPLETED"
        assert st["snapshot"]["pending_hitl"] is None
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def test_live_frontend_minimized_memory_shows_live_content_and_read_more_ui(tmp_path):
    from memory import MemoryService, MemorySettingsUpdate, PrincipalScope

    svc = MemoryService(db_path=tmp_path / "live_mem.sqlite3", owner_id="owner_live")
    principal = PrincipalScope(owner_id="owner_live", workspace_id="default", active_session=True)
    svc.update_settings(principal, MemorySettingsUpdate(memory_enabled=True, retrieval_enabled=True))
    svc.save_explicit_contact(
        principal,
        person_name="Priya",
        predicate="contact.email",
        value="priya.secret@example.com",
    )

    long_prompt = "Draft concise summary: " + ("alpha beta gamma delta " * 30)
    long_output = "Tool completed output: " + ("line item detail " * 30)

    class EchoDesktopWorker:
        def execute_task(self, objective, **kwargs):
            with desktop_trace_task("d-live-min", objective) as rec:
                rec.emit(
                    "TOOL",
                    "tool_call_completed",
                    tool_name="write_note",
                    success=True,
                    output=long_output,
                    elapsed_seconds=0.12,
                )
            return SimpleNamespace(
                status=SimpleNamespace(value="COMPLETED"),
                summary="Wrote concise note",
                answer="Note written",
                outcome=None,
                errors=[],
                execution_metadata=None,
                artifacts=[],
            )

    def fake_decide(prompt, response_type, **kwargs):
        from agent.llm import MainLLMResponse, MainLLMResponseType
        from agent.tracer import record_event

        if response_type == MainLLMResponseType.PLAN:
            record_event("LLM", "request_started", role="planning", model="test-model", prompt=long_prompt, prompt_chars=len(long_prompt))
            record_event("LLM", "response_received", role="planning", model="test-model", raw=long_output, duration_ms=15.0)
            return MainLLMResponse(
                type=MainLLMResponseType.PLAN,
                data={
                    "needs_clarification": False,
                    "steps": [
                        {
                            "id": "s1",
                            "description": "Write detailed summary note via desktop worker",
                            "agent_type": "DESKTOP",
                            "dependencies": [],
                            "expected_outcome": "Saved",
                            "requires_gui": False,
                        }
                    ],
                },
            )
        if response_type == MainLLMResponseType.EVALUATION:
            return MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={"step_succeeded": True, "summary": "Desktop step succeeded"})
        return MainLLMResponse(type=MainLLMResponseType.VERIFICATION, data={"objective_achieved": True, "answer": "All done"})

    manager = LiveRunManager(
        agent_factory=lambda h: MainAgent(
            desktop_agent=EchoDesktopWorker(),
            human_handler=h,
            memory_service=svc,
            principal=principal,
            diagnostic_mode="minimized",
        ),
        memory_service=svc,
    )
    server, _ = create_server(host="127.0.0.1", port=0, manager=manager)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "renderPreviewWithMore" in html
            assert "more-dropdown" in html
            assert "Read more" in html
            assert "Show less" in html

        with patch.object(MainLLMEngine, "decide", side_effect=fake_decide), patch(
            "agent.tracer.DEFAULT_RUNS_ROOT", tmp_path / "main-runs"
        ), patch.dict("os.environ", {"DESKTOP_AGENT_TRACE_DIR": str(tmp_path / "desk-traces")}):
            code, _ = _http_json(
                f"http://127.0.0.1:{port}/api/run",
                {"objective": "Write a detailed note for me"},
            )
            assert code == 200
            deadline = time.time() + 10.0
            st = None
            while time.time() < deadline:
                _, st = _http_json(f"http://127.0.0.1:{port}/api/state?after=0")
                if not st["snapshot"]["running"] and st["snapshot"]["status"] == "COMPLETED":
                    break
                time.sleep(0.04)

            assert st is not None
            snap = st["snapshot"]
            events = st["events"]
            assert snap["plan_steps"][0]["description"] == "Write detailed summary note via desktop worker"

            req_ev = next(ev for ev in events if ev["phase"] == "LLM" and ev["event"] == "request_started")
            assert req_ev["data"]["prompt"] == long_prompt
            tool_ev = next(ev for ev in events if ev["phase"] == "TOOL" and ev["event"] == "tool_call_completed")
            assert tool_ev["data"]["output"] == long_output

            # Disk trace stays strictly minimized!
            trace_file = Path(snap["final_result"]["trace_path"])
            disk_text = trace_file.read_text(encoding="utf-8")
            assert "<minimized>" in disk_text
            assert long_prompt not in disk_text
            assert "Write detailed summary note via desktop worker" not in disk_text
    finally:
        server.shutdown()
        server.server_close()
        manager.close()
