import unittest
from unittest.mock import patch

from agent.agent_state import AgentState, AgentStatus, AgentType, HumanInterventionKind, HumanInterventionRequest, TaskStep, TaskStepStatus, WorkerReport
from agent.execution import MainExecutionController
from agent.llm import MainLLMEngine, MainLLMResponse, MainLLMResponseType
from agent.task_interpreter import TaskInterpreter
from agent.verification import MainVerifier


class Phase01Contracts(unittest.TestCase):
    def test_decision_types_are_real_booleans(self):
        for kind, payload in [(MainLLMResponseType.EVALUATION, '{"step_succeeded":"false"}'),
                              (MainLLMResponseType.VERIFICATION, '{"objective_achieved":"false"}')]:
            self.assertTrue(MainLLMEngine.parse_response(payload, kind).is_error())

    def test_unavailable_step_audit_does_not_mark_success(self):
        state = AgentState()
        step = TaskStep(id='s1', description='Save a file', agent_type=AgentType.DESKTOP)
        state.plan = [step]
        with patch.object(MainLLMEngine, 'decide', return_value=MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, reason='bad JSON')):
            MainExecutionController._evaluate_result(step, WorkerReport(status='COMPLETED', summary='saved'), state)
        self.assertEqual(step.status, TaskStepStatus.FAILED)

    def test_unavailable_final_verification_does_not_mark_success(self):
        state = AgentState()
        state.plan = [TaskStep(id='s1', description='Task', status=TaskStepStatus.COMPLETED)]
        with patch.object(MainLLMEngine, 'decide', return_value=MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR, reason='bad JSON')):
            MainVerifier.verify(state)
        self.assertEqual(state.status, AgentStatus.FAILED)

    def test_successful_final_verification_clears_transient_errors(self):
        state = AgentState()
        state.plan = [TaskStep(id='s1', description='Task', status=TaskStepStatus.COMPLETED)]
        state.errors = ['No executable steps available and plan is incomplete.']
        response = MainLLMResponse(
            type=MainLLMResponseType.VERIFICATION,
            data={'objective_achieved': True, 'answer': 'Done', 'evidence': ['verified']},
        )
        with patch.object(MainLLMEngine, 'decide', return_value=response):
            MainVerifier.verify(state)
        self.assertEqual(state.status, AgentStatus.COMPLETED)
        self.assertEqual(state.errors, [])

    def test_approval_parse_error_stays_pending(self):
        request = HumanInterventionRequest(kind=HumanInterventionKind.APPROVAL, reason='Approve?', prompt='Approve?')
        with patch.object(MainLLMEngine, 'decide', return_value=MainLLMResponse(type=MainLLMResponseType.PARSE_ERROR)):
            _, decision = TaskInterpreter.interpret_human_reply(AgentState(), request, 'maybe')
        self.assertIsNone(decision)

    def test_discovered_ambiguity_pauses_downstream(self):
        state = AgentState(status=AgentStatus.DELEGATING)
        step = TaskStep(id='s1', description='Find recipient', agent_type=AgentType.DESKTOP)
        state.plan = [step, TaskStep(id='s2', description='Draft', dependencies=['s1'], agent_type=AgentType.BROWSER)]
        response = MainLLMResponse(type=MainLLMResponseType.EVALUATION, data={
            'step_succeeded': True, 'summary': 'Two matches', 'needs_clarification': True,
            'clarification_question': 'Which recipient?', 'needs_replanning': False})
        with patch.object(MainLLMEngine, 'decide', return_value=response):
            MainExecutionController._evaluate_result(step, WorkerReport(status='COMPLETED', summary='Two matches'), state)
        self.assertEqual(state.status, AgentStatus.WAITING_FOR_HUMAN)
        self.assertEqual(state.plan[1].status, TaskStepStatus.PENDING)
        self.assertEqual(state.pending_human_request.prompt, 'Which recipient?')


if __name__ == '__main__':
    unittest.main()
