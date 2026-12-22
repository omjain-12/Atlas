import tempfile
import unittest
from pathlib import Path

from agent.agent_state import AgentState, AgentType, TaskStep, TaskStepStatus, WorkerReport
from agent.artifact_evidence import paths_in_text, register_artifacts
from agent.worker_adapter import WorkerAdapter
from agent.verification import MainVerifier


class EvidenceTests(unittest.TestCase):
    def test_full_paths_and_distinct_aliases(self):
        with tempfile.TemporaryDirectory() as td:
            first = Path(td) / 'Notes for Friday' / 'report.txt'
            second = Path(td) / 'Other folder' / 'report.txt'
            for path in (first, second):
                path.parent.mkdir()
                path.write_text(path.parent.name, encoding='utf-8')
            text = f'Check {first} and {second} before completion.'
            self.assertEqual(paths_in_text(text), [str(first), str(second)])
            state = AgentState()
            state.plan = [TaskStep(id='s1', description='Write reports', status=TaskStepStatus.COMPLETED)]
            state.plan[0].answer = text
            found = MainVerifier._verify_files_on_disk(state)
            self.assertEqual(len(found), 2)
            self.assertTrue(all(v['exists'] for v in found.values()))

    def test_artifact_producer_and_content(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'note.txt'
            path.write_text('évidence', encoding='utf-8')
            state = AgentState()
            step = TaskStep(id='s1', description='Write')
            register_artifacts(state, step, {'note': str(path)})
            self.assertEqual(state.artifact_metadata['note']['producer_step'], 's1')
            self.assertIn('évidence', state.artifact_metadata['note']['content_preview'])

    def test_long_source_preserves_tail_and_never_claims_full_access(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'policy.txt'
            path.write_text('begin\n' + 'unrelated\n' * 4000 + 'Trainee exception at end', encoding='utf-8')
            preview = WorkerAdapter._read_text_artifact_preview(str(path))
            self.assertIn('Trainee exception at end', preview)
            state = AgentState(run_dir=td)
            source = TaskStep(id='s1', description='Extract policy', status=TaskStepStatus.COMPLETED)
            source.answer = 'A' * 33000
            target = TaskStep(id='s2', description='Summarize', agent_type=AgentType.MAIN, dependencies=['s1'])
            state.plan = [source, target]
            self.assertTrue(WorkerAdapter._build_upstream_handoff(target, state).startswith('INSUFFICIENT_UPSTREAM_DATA:'))


if __name__ == '__main__':
    unittest.main()
