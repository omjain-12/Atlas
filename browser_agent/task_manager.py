from contextlib import ExitStack, nullcontext
import time

from loguru import logger

from agent.rulebook import AgentScope, RulePhase, select_trusted_skills
from capabilities.budget import bind_budget, get_budget
from capabilities.cancellation import RunCancelledError

from .execution import BrowserExecutionController
from .message_manager import MessageManager
from .models import (
    AgentStatus,
    BrowserAgentState,
    BrowserTask,
    BrowserTaskResult,
    ObservationConfig,
)
from .observation import BrowserObservationManager
from .planner import LocalPlanner
from .result import ResultManager
from .session import (
    ATLAS_PROFILE_DIR,
    CHROME_EXECUTABLE_PATH,
    BrowserSessionManager,
)
from .tools.registry import BrowserToolRegistry


def _trace_mod():
    try:
        from . import trace_viewer

        return trace_viewer
    except ImportError:
        return None


def record_event(*args, **kwargs):
    mod = _trace_mod()
    if mod is not None:
        mod.record_event(*args, **kwargs)


def trace_run(*args, **kwargs):
    mod = _trace_mod()
    return mod.trace_run(*args, **kwargs) if mod is not None else nullcontext(None)


class BrowserTaskManager:
    @staticmethod
    def run(
        task: BrowserTask, session_manager: BrowserSessionManager = None
    ) -> BrowserTaskResult:
        if not task.objective.strip():
            raise ValueError("Task objective cannot be empty")

        logger.info("Starting browser task={} objective={}", task.task_id, task.objective)
        state = BrowserAgentState(task=task)
        state.status = AgentStatus.INITIALIZING
        state.trajectory = LocalPlanner.initialize(task)

        owns_session = session_manager is None
        isolated_session = bool(
            isinstance(task.context, dict) and task.context.get("isolated_session")
        )
        if owns_session:
            if isolated_session:
                session_manager = BrowserSessionManager(
                    headless=flag_enabled("ATLAS_ISOLATED_HEADLESS", True),
                    user_data_dir=None,
                )
            else:
                session_manager = BrowserSessionManager(
                    headless=False,
                    user_data_dir=str(ATLAS_PROFILE_DIR),
                    profile_name="Default",
                    executable_path=CHROME_EXECUTABLE_PATH,
                )

        try:
            has_retry_note = any(
                isinstance(instr, str) and instr.startswith("CORRECTION FROM PREVIOUS ATTEMPT:")
                for instr in (task.instructions or [])
            )
            start_fresh = (
                owns_session
                and not has_retry_note
                and (not isinstance(task.context, dict) or task.context.get("start_fresh_tab", True))
            )
            if start_fresh:
                pages = session_manager.get_pages()
                if pages:
                    active_url = str(getattr(session_manager.get_active_page(), "url", "") or "").strip()
                    if active_url not in ("", "about:blank", "chrome://newtab/", "chrome://new-tab-page/", "edge://newtab/"):
                        session_manager.new_tab()

            obs_config = None
            if isinstance(task.context, dict) and isinstance(
                task.context.get("observation_config"), dict
            ):
                obs_config = ObservationConfig(**task.context["observation_config"])

            task_context = task.context if isinstance(task.context, dict) else {}
            attempt_dir = task_context.get("attempt_dir")
            observation_manager = BrowserObservationManager(
                session_manager, task_id=task.task_id, config=obs_config
            )
            registry = BrowserToolRegistry(
                session_manager,
                attempt_dir=attempt_dir,
                context=task_context or None,
            )
            if attempt_dir and hasattr(session_manager, "set_step_downloads_dir"):
                session_manager.set_step_downloads_dir(registry.runtime.downloads_dir)
            raw_tools_spec = (
                registry.describe_compact(include_all=True)
                if hasattr(registry, "describe_compact")
                else ""
            )
            tools_spec = raw_tools_spec if isinstance(raw_tools_spec, str) else ""
            raw_tools_hash = (
                registry.tools_schema_hash(include_all=True)
                if hasattr(registry, "tools_schema_hash")
                else ""
            )
            tools_hash = raw_tools_hash if isinstance(raw_tools_hash, str) else ""
            message_manager = MessageManager(
                task,
                tools_spec=tools_spec,
                tool_schema_hash=tools_hash,
            )
            with trace_run(
                task.task_id,
                task.objective,
                registry.runtime.directory,
                task=task,
            ) as recorder:
                task_skill_ids = select_trusted_skills(
                    AgentScope.BROWSER,
                    RulePhase.EXECUTION,
                    explicit_skill_ids=(
                        task_context.get("skill_ids")
                        if isinstance(task_context.get("skill_ids"), (list, tuple))
                        else ()
                    ),
                    task_text=" ".join(
                        part for part in (task.objective, getattr(task, "expected_outcome", "") or "") if part
                    ),
                    context=task_context,
                )
                message_manager.skill_ids = task_skill_ids
                try:
                    with ExitStack() as budget_stack:
                        if get_budget() is None:
                            budget_stack.enter_context(
                                bind_budget(time.monotonic() + float(task.budget.max_time_seconds))
                            )
                        BrowserExecutionController.run(
                            state,
                            observation_manager,
                            registry,
                            message_manager,
                        )
                except RunCancelledError:
                    state.status = AgentStatus.CANCELLED
                    record_event("STATE", "status_changed", status=state.status, reason="cancelled")
                finally:
                    if attempt_dir and hasattr(session_manager, "set_step_downloads_dir"):
                        session_manager.set_step_downloads_dir(None)
                state.artifact_paths = registry.runtime.artifacts[:]
                result = ResultManager.build(state)
                record_event("RESULT", "task_finished", result=result)
                if recorder is not None:
                    recorder.close()
                    for artifact in (recorder.path, recorder.html_path):
                        if artifact is not None and artifact.is_file():
                            registry.runtime._register_artifact(artifact)
            state.artifact_paths = registry.runtime.artifacts[:]
            final_result = ResultManager.build(state)
            registry.runtime.write_result(final_result)
            return final_result
        finally:
            if owns_session:
                logger.debug(
                    "Disconnecting Playwright while leaving Atlas Chrome open after task={}.",
                    task.task_id,
                )
                if isolated_session or not session_manager._owns_browser:
                    session_manager.stop()

    @staticmethod
    def cancel(state: BrowserAgentState) -> BrowserTaskResult:
        state.status = AgentStatus.CANCELLED
        return ResultManager.build(state)
