import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('presets', Path(__file__).resolve().parents[1] / 'agent/benchmark_presets.py')
presets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(presets)


class PresetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name)

    def prepare(self, tid):
        return presets.prepare(tid, 'http://127.0.0.1:8765', self.runs)

    def test_all_prompts_bound_and_isolated(self):
        tasks = presets.catalog()
        self.assertEqual(len({t['id'] for t in tasks}), 20)
        for task in tasks:
            run = self.prepare(task['id'])
            self.assertNotRegex(run['objective'], r'\{(?:ROOT|SITE|MAIL)\}')
            self.assertTrue(run['objective'])
            self.assertTrue(task['comment'])
        a, b = self.prepare('T06'), self.prepare('T06')
        self.assertNotEqual(a['root'], b['root'])
        self.assertEqual((Path(a['root']) / 'expenses.csv').read_bytes(), (Path(a['root']) / '_initial_inputs/expenses.csv').read_bytes())

    def test_retry_and_permanent_failure(self):
        run = self.prepare('T14')
        url = '/benchmark/' + run['run_id']
        self.assertEqual(presets.fixture_response(url+'/stock', runs=self.runs)[0], 503)
        self.assertEqual(presets.fixture_response(url+'/stock', runs=self.runs)[0], 200)
        self.assertEqual(presets.fixture_response(url+'/shop-c', runs=self.runs)[0], 503)

    def test_draft_persists_without_send(self):
        run = self.prepare('T16')
        url = '/benchmark/' + run['run_id'] + '/mail'
        payload = b'thread=mira-new&to=mira%40example.test&subject=Review&message=Thanks&action=draft'
        presets.fixture_response(url, 'POST', payload, self.runs)
        response = presets.fixture_response(url+'?thread=mira-new', runs=self.runs)[2]
        self.assertIn(b'Thanks', response)
        state = json.loads((Path(run['root'])/'_fixture_state.json').read_text())
        self.assertEqual(len(state['drafts']), 1)
        self.assertEqual(state['sends'], [])
        other = self.prepare('T16')
        self.assertEqual(json.loads((Path(other['root'])/'_fixture_state.json').read_text())['drafts'], {})

    def test_pages_and_pdf(self):
        run = self.prepare('T09')
        prefix = '/benchmark/' + run['run_id'] + '/'
        for page in ['hours','registration','museum','travel-blog','suppliers?page=2','handbooks','feedback','venues','workshop-suppliers','mail']:
            self.assertEqual(presets.fixture_response(prefix+page, runs=self.runs)[0], 200, page)
        for page in ['staff.pdf','volunteer.pdf']:
            response = presets.fixture_response(prefix+page, runs=self.runs)
            self.assertTrue(response[2].startswith(b'%PDF-'))
        self.assertEqual(presets.fixture_response(prefix+'../../.env', runs=self.runs)[0], 404)


if __name__ == '__main__':
    unittest.main()
