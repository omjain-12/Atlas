from loguru import logger
from .models import BrowserTask, BrowserTaskResult, BrowserAgentState, AgentStatus
from .planner import LocalPlanner
from .observation import BrowserObservationManager
from .milestone import MilestoneEvaluator
from .execution import BrowserExecutionController
from .result import ResultManager
from .session import BrowserSessionManager
from .tools.registry import BrowserToolRegistry


class BrowserTaskManager:
    @staticmethod
    def run(task: BrowserTask, session_manager: BrowserSessionManager = None) -> BrowserTaskResult:
        if not task.objective:
            raise ValueError("Task objective cannot be empty")

        logger.info(f"Starting BrowserTask: {task.objective}")
        state = BrowserAgentState(task=task)
        
        # Start session if not provided
        owns_session = False
        if session_manager is None:
            logger.debug("No session_manager provided, creating a new BrowserSessionManager.")
            session_manager = BrowserSessionManager()
            owns_session = True
        else:
            logger.debug("Using provided session_manager.")

        try:
            # Planning Phase
            logger.info("Entering PLANNING phase.")
            state.status = AgentStatus.PLANNING
            trajectory = LocalPlanner.create_trajectory(task)
            state.trajectory = trajectory
            logger.debug(f"Created trajectory with {len(trajectory.milestones)} milestones.")

            # Initial Environment Scan
            logger.info("Performing initial environment scan.")
            obs_manager = BrowserObservationManager(session_manager)
            registry = BrowserToolRegistry(session_manager)
            
            state.current_observation = obs_manager.observe()
            MilestoneEvaluator.scan_and_skip_satisfied_milestones(state)
            
            logger.debug(f"Current milestone ID after scan: {state.current_milestone_id}")

            # Execution
            logger.info("Entering EXECUTING phase.")
            state.status = AgentStatus.EXECUTING
            BrowserExecutionController.run(state, obs_manager, registry)

            # Result
            logger.info("Task execution completed. Building result.")
            return ResultManager.build(state)
            
        finally:
            if owns_session:
                logger.debug("Stopping automatically created BrowserSessionManager.")
                session_manager.stop()

    @staticmethod
    def cancel(state: BrowserAgentState) -> BrowserTaskResult:
        state.status = AgentStatus.CANCELLED
        return ResultManager.build(state)
