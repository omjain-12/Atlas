from contextlib import nullcontext

from loguru import logger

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
        message_manager = MessageManager(task)

        owns_session = session_manager is None
        if owns_session:
            session_manager = BrowserSessionManager(
                headless=False,
                user_data_dir=str(ATLAS_PROFILE_DIR),
                profile_name="Default",
                executable_path=CHROME_EXECUTABLE_PATH,
            )

        try:
            obs_config = None
            if isinstance(task.context, dict) and isinstance(
                task.context.get("observation_config"), dict
            ):
                obs_config = ObservationConfig(**task.context["observation_config"])

            observation_manager = BrowserObservationManager(
                session_manager, task_id=task.task_id, config=obs_config
            )
            registry = BrowserToolRegistry(session_manager)
            with trace_run(
                task.task_id,
                task.objective,
                registry.runtime.directory,
                task=task,
            ) as recorder:
                BrowserExecutionController.run(
                    state,
                    observation_manager,
                    registry,
                    message_manager,
                )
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
                if not session_manager._owns_browser:
                    session_manager.stop()

    @staticmethod
    def cancel(state: BrowserAgentState) -> BrowserTaskResult:
        state.status = AgentStatus.CANCELLED
        return ResultManager.build(state)
