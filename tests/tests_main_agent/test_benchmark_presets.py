import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    'presets', Path(__file__).resolve().parents[2] / 'agent/benchmark_presets.py'
)
presets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(presets)


class PresetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name)

    def prepare(self, tid):
        return presets.prepare(tid, 'http://127.0.0.1:8765', self.runs)

    def test_live_catalog_has_twenty_bound_prompts(self):
        tasks = presets.catalog()
        self.assertEqual([task['id'] for task in tasks], [f'T{i:02}' for i in range(1, 21)])
        self.assertEqual(len({task['id'] for task in tasks}), 20)
        for task in tasks:
            run = self.prepare(task['id'])
            self.assertNotRegex(run['objective'], r'\{(?:ROOT|SITE|MAIL)\}')
            self.assertIn('https://', run['objective'])
            self.assertNotIn('/benchmark/' + run['run_id'], run['objective'])
            self.assertTrue(run['objective'])
            self.assertTrue(task['comment'])

    def test_local_inputs_are_isolated_and_unchanged(self):
        first, second = self.prepare('T05'), self.prepare('T05')
        self.assertNotEqual(first['root'], second['root'])
        source = Path(first['root']) / 'inventory.csv'
        snapshot = Path(first['root']) / '_initial_inputs/inventory.csv'
        self.assertEqual(source.read_bytes(), snapshot.read_bytes())
        self.assertNotIn('/benchmark/', first['objective'])

    def test_catalog_contains_real_service_mix_and_followups(self):
        tasks = {task['id']: task for task in presets.catalog()}
        prompts = '\n'.join(task['objective'] for task in tasks.values())
        for domain in (
            'github.com',
            'docs.google.com',
            'sheets.google.com',
            'calendar.google.com',
            'mail.google.com',
            'linkedin.com',
            'indeed.com',
            'google.com/maps',
            'pypi.org',
            'stackoverflow.com',
            'selenium.dev',
            'outlook.live.com',
        ):
            self.assertIn(domain, prompts)
        self.assertIn('omjain-12', tasks['T17']['follow_up'])
        self.assertIn('Cancel the cleanup', tasks['T19']['follow_up'])


if __name__ == '__main__':
    unittest.main()
