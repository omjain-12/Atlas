import tempfile
import unittest
from pathlib import Path

from agent.agent_state import AgentState, AgentType, TaskStep, TaskStepStatus, WorkerReport
from agent.artifact_evidence import filenames_in_text, paths_in_text, referenced_paths, register_artifacts
from agent.data_contract import build_browser_contract, compact_browser_contract, semantic_contract_errors, validate_downstream_records
from agent.worker_adapter import WorkerAdapter
from agent.verification import MainVerifier


class EvidenceTests(unittest.TestCase):
    def test_browser_prompt_contract_keeps_records_without_duplicate_narrative(self):
        content = '{"contract_type":"atlas.browser.result","source_step_id":"s1","tables":[{"headers":["ID"],"rows":[{"ID":"A1"}]}],"source_text":"repeated narrative"}'
        compact = compact_browser_contract(content)
        self.assertIn('"tables"', compact)
        self.assertNotIn('repeated narrative', compact)

    def test_browser_contract_normalizes_json_array_and_columns_data_shapes(self):
        step = TaskStep(id='s1', description='Extract rows', agent_type=AgentType.BROWSER)
        report = WorkerReport(
            status='COMPLETED',
            summary='Rows: [{"SupplierID":"S001","Name":"Supplier 1","City":"City 1"}]',
            deliverable_contents={
                'source.json': '{"tables":[{"columns":["SupplierID","Name","City"],"data":[["S001","Supplier 1","City 1"]]}]}'
            },
        )
        payload = build_browser_contract(step, report)
        self.assertEqual(len(payload['tables']), 1)
        self.assertEqual(payload['tables'][0]['rows'][0]['SupplierID'], 'S001')
        self.assertEqual(payload['tables'][0]['columns'], ['SupplierID', 'Name', 'City'])

    def _browser_and_desktop_state(self, root: Path, output_rows: str):
        state = AgentState(run_dir=str(root))
        browser = TaskStep(id='s1', description='Extract supplier rows', agent_type=AgentType.BROWSER,
                           status=TaskStepStatus.COMPLETED)
        browser.worker_report = WorkerReport(
            status='COMPLETED',
            summary=(
                '| SupplierID | Name | City |\n'
                '|---|---|---|\n'
                '| S001 | Supplier 1 | City 1 |\n'
                '| S002 | Supplier 2 | City 2 |\n'
            ),
        )
        browser.worker_report = WorkerAdapter.persist_browser_result(state, browser, browser.worker_report)
        register_artifacts(state, browser, browser.worker_report.artifacts)

        output = root / 'suppliers.csv'
        output.write_text(output_rows, encoding='utf-8')
        desktop = TaskStep(id='s2', description='Write supplier CSV', agent_type=AgentType.DESKTOP,
                           dependencies=['s1'], status=TaskStepStatus.COMPLETED,
                           produced_artifacts={'s2:suppliers.csv': str(output)})
        desktop.worker_report = WorkerReport(status='COMPLETED', artifacts={'s2:suppliers.csv': str(output)})
        state.plan = [browser, desktop]
        return state, browser, desktop, output

    def test_browser_result_is_persisted_as_structured_contract(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, browser, _, _ = self._browser_and_desktop_state(
                root, 'SupplierID,Name,City\nS001,Supplier 1,City 1\nS002,Supplier 2,City 2\n'
            )
            contract = Path(browser.worker_report.artifacts['s1:browser_result'])
            payload = __import__('json').loads(contract.read_text(encoding='utf-8'))
            self.assertEqual(payload['contract_type'], 'atlas.browser.result')
            self.assertEqual(payload['tables'][0]['rows'][0]['Name'], 'Supplier 1')
            self.assertIn('s1:browser_result', state.artifact_registry)

    def test_desktop_contract_is_exactly_checked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, _, desktop, _ = self._browser_and_desktop_state(
                root, 'SupplierID,Name,City\nS001,Acme Corporation,New York\nS002,Supplier 2,City 2\n'
            )
            errors = validate_downstream_records(state, desktop)
            self.assertTrue(errors)
            self.assertIn('row 2', errors[0])
            self.assertTrue(semantic_contract_errors(state))

    def test_desktop_contract_accepts_exact_rows_and_is_passed_directly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state, browser, desktop, _ = self._browser_and_desktop_state(
                root, 'SupplierID,Name,City\nS001,Supplier 1,City 1\nS002,Supplier 2,City 2\n'
            )
            errors = validate_downstream_records(state, desktop)
            self.assertEqual(errors, [])
            kwargs = WorkerAdapter.build_task_kwargs(
                desktop, desktop.description, state, type('Worker', (), {'execute_task': lambda self, *a, **k: None})()
            )
            instructions = '\n'.join(kwargs['instructions'])
            self.assertIn(browser.worker_report.artifacts['s1:browser_result'], instructions)
            self.assertIn('Copy the records and field values exactly', instructions)

    def test_filename_detection_does_not_capture_prose_as_a_path(self):
        names = filenames_in_text('Confirmed successful export of 12 unique suppliers to suppliers.csv')
        self.assertEqual(names, ['suppliers.csv'])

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

    def test_bare_output_names_resolve_next_to_run_scoped_full_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'run folder'
            root.mkdir()
            source = root / 'source.csv'
            output = root / 'clean.csv'
            source.write_text('ID,Amount\nA1,20\n', encoding='utf-8')
            output.write_text('ID,Amount\nA1,20\n', encoding='utf-8')
            state = AgentState()
            step = TaskStep(id='s1', description='Create clean.csv')
            register_artifacts(
                state,
                step,
                {},
                texts=[f'Read {source}; create clean.csv and verify it.'],
            )
            self.assertEqual(state.artifact_registry['s1:clean.csv'], str(output))
            self.assertIn(str(output), referenced_paths([f'Read {source}; create clean.csv']).values())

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
