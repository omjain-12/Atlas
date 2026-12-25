from types import SimpleNamespace

from agent.agent_state import AgentState, AgentType, TaskStep
from agent.worker_adapter import WorkerAdapter
from browser_agent.message_manager import MessageManager
from browser_agent.models import BrowserTask
from desktop_agent.prompts import SYSTEM_PROMPT as DESKTOP_SYSTEM_PROMPT


def test_browser_system_prompt_has_optional_vs_mandatory_login_policy():
    msg = MessageManager(BrowserTask(objective="Check page")).system_message["content"]
    assert "OPTIONAL login popup" in msg
    assert "MANDATORY" in msg
    assert "Escape" in msg
    assert "Continue as guest" in msg
    assert "Gmail" in msg and "GitHub" in msg
    assert "Never ask the user to paste passwords" in msg
    assert "click Done" in msg


def test_worker_adapter_browser_instructions_include_login_policy_and_resume():
    state = AgentState()
    step = TaskStep(
        id="s1",
        description="Check GitHub notifications",
        agent_type=AgentType.BROWSER,
    )
    worker = SimpleNamespace(execute_task=lambda **kwargs: None)
    kwargs = WorkerAdapter.build_task_kwargs(step, step.description, state, worker)
    joined = "\n".join(kwargs["instructions"])
    assert "OPTIONAL sign-in popups" in joined
    assert "MANDATORY" in joined
    assert "Never ask for passwords" in joined

    step.human_approvals.append(
        {
            "reason": "Please log in to GitHub in Chrome.",
            "decision": "APPROVE",
            "message": "Done",
        }
    )
    resumed_kwargs = WorkerAdapter.build_task_kwargs(step, step.description, state, worker)
    resumed_joined = "\n".join(resumed_kwargs["instructions"])
    assert "HUMAN APPROVE RECEIVED" in resumed_joined
    assert "do not repeat the same human prompt" in resumed_joined


def test_desktop_system_prompt_has_login_policy():
    assert "Login policy:" in DESKTOP_SYSTEM_PROMPT
    assert "optional sign-in" in DESKTOP_SYSTEM_PROMPT
    assert "mandatory for the requested work" in DESKTOP_SYSTEM_PROMPT
    assert "Never ask for passwords" in DESKTOP_SYSTEM_PROMPT
