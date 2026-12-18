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
            BrowserExecutionController.run(
                state,
                observation_manager,
                registry,
                message_manager,
            )
            result = ResultManager.build(state)
            registry.runtime.write_result(result)
            state.artifact_paths = registry.runtime.artifacts[:]
            return ResultManager.build(state)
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
