from loguru import logger
from .models import BrowserAgentState, AgentStatus, ToolCall, ToolResult, ActionRecord
from .observation import BrowserObservationManager
from .milestone import MilestoneEvaluator
from .context import ContextManager
from .llm import LLMEngine, LLMResponseType
from .loop_guard import LoopGuard
from .recovery import RecoveryManager
from .planner import LocalPlanner
from .tools.registry import BrowserToolRegistry


class ToolExecutor:
    @staticmethod
    def execute(registry: BrowserToolRegistry, tool_call: ToolCall) -> ToolResult:
        logger.info(f"Executing tool: {tool_call.tool_name} with params: {tool_call.arguments}")
        result = registry.execute(tool_call)
        if result.success:
            logger.debug(f"Tool {tool_call.tool_name} succeeded.")
        else:
            logger.error(f"Tool {tool_call.tool_name} failed: {result.error}")
        return result


class BrowserExecutionController:
    @staticmethod
    def run(state: BrowserAgentState, obs_manager: BrowserObservationManager, registry: BrowserToolRegistry):
        logger.info("BrowserExecutionController started run loop.")
        while state.status == AgentStatus.EXECUTING:
            logger.debug(f"Action count: {state.total_actions}/{state.task.budget.max_actions}")
            if state.total_actions >= state.task.budget.max_actions:
                logger.warning("Max actions budget reached. Failing task.")
                state.status = AgentStatus.FAILED
                break

            # 1. Automatic Internal Observation
            state.current_observation = obs_manager.observe()
            logger.debug(f"Observed URL: {state.current_observation.url}")

            # 2. Milestone Evaluation
            current_milestone = LocalPlanner.get_active_milestone(state)
            if not current_milestone:
                # All milestones finished
                logger.info("All milestones completed. Moving to VERIFYING status.")
                state.status = AgentStatus.VERIFYING
                break

            # 3. Context & LLM
            context_prompt = ContextManager.build(state, registry)
            
            import os
            complexity = getattr(current_milestone, "complexity", "reasoning")
            model_name = os.environ.get(
                "EXECUTION_MODELS_FAST" if complexity == "mechanical" else "EXECUTION_MODELS_FULL",
                "openai/qwen.qwen3-235b-a22b-2507"
            )
            
            logger.debug(f"Querying LLM for next action (complexity: {complexity}, model: {model_name})...")
            response = LLMEngine.decide(context_prompt, model_name=model_name)
            logger.debug(f"LLM Response Type: {response.type}")

            # 4. Handle LLM Response
            if response.is_tool_call() and response.tool_calls:
                for tool_call in response.tool_calls:
                    if state.status != AgentStatus.EXECUTING:
                        break
                        
                    result = ToolExecutor.execute(registry, tool_call)

                    record = ActionRecord(
                        milestone_id=current_milestone.milestone_id,
                        observation=state.current_observation,
                        llm_intent=response.intent or "No intent provided",
                        tool_call=tool_call,
                        tool_result=result,
                    )

                    state.action_history.append(record)
                    state.total_actions += 1

                    loop_warning = LoopGuard.detect_loop(state.action_history)
                    if loop_warning:
                        logger.warning(f"Loop detected: {loop_warning}. Attempting recovery.")
                        state.status = AgentStatus.RECOVERING
                        RecoveryManager.attempt_recovery(state, loop_warning)
                        break

                    if not result.success:
                        state.consecutive_failures += 1
                        logger.warning(f"Consecutive failures: {state.consecutive_failures}")
                        if state.consecutive_failures > state.task.budget.max_consecutive_failures:
                            logger.error("Max consecutive failures reached. Attempting recovery.")
                            state.status = AgentStatus.RECOVERING
                            RecoveryManager.attempt_recovery(
                                state, "Repeated tool failures"
                            )
                        break  # Stop executing further tool calls in chain if one fails
                    else:
                        state.consecutive_failures = 0

            elif response.is_milestone_satisfied():
                logger.info("LLM reported milestone satisfied.")
                LocalPlanner.advance(state, response.evidence)

            elif response.needs_replanning():
                logger.info(f"LLM requested replanning. Reason: {response.reason}")
                state.status = AgentStatus.REPLANNING
                new_trajectory = LocalPlanner.replan(state, response.reason)
                if new_trajectory:
                    logger.info("Replanning successful.")
                    state.trajectory = new_trajectory
                    state.status = AgentStatus.EXECUTING
                    state.consecutive_failures = 0
                else:
                    logger.error("Replanning failed.")
                    state.status = AgentStatus.FAILED

            elif response.type == LLMResponseType.NEEDS_HUMAN:
                logger.info("LLM requested human intervention.")
                state.status = AgentStatus.WAITING_FOR_HUMAN
                break

            else:  # PARSE_ERROR
                state.consecutive_failures += 1
                logger.error(f"Parse error from LLM. Consecutive failures: {state.consecutive_failures}")
                if state.consecutive_failures > 3:
                    logger.critical("Too many parse errors. Failing task.")
                    state.status = AgentStatus.FAILED
                    break
