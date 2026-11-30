"""Unit checks for the repository runner: python3 -m unittest discover -s ci/dlab_runner -p 'test_*.py'."""
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import RunnerError, digest  # noqa: E402
import execute  # noqa: E402
import inventory  # noqa: E402
import reports  # noqa: E402
import workspace  # noqa: E402

UNIT = 'radio-ingestion:ro.bitboy.dailysignals.ExampleTest#works'
DB = 'radio-persistence:ro.bitboy.dailysignals.RepositoryPostgresTest#stores'


def case(status='passed', seconds=0.5):
    element = ET.Element('testcase', name='works', classname='ro.bitboy.dailysignals.ExampleTest', time=str(seconds))
    if status == 'failed':
        ET.SubElement(element, 'failure')
    if status == 'skipped':
        ET.SubElement(element, 'skipped')
    return {'status': status, 'seconds': seconds, 'element': element}


class ResolveTest(unittest.TestCase):
    key = ('radio-ingestion', 'ro.bitboy.dailysignals.ExampleTest', 'works')

    def test_zero_expected_cases_is_an_error(self):
        status, _, message, _ = reports.resolve([], {})
        self.assertEqual(('error', 'the selection matches zero tests'), (status, message))

    def test_missing_case_is_an_error_not_a_failure(self):
        status, counts, message, _ = reports.resolve([self.key], {})
        self.assertEqual('error', status)
        self.assertEqual(1, counts['missing'])
        self.assertIn('did not run', message)

    def test_skipped_case_means_the_environment_is_unverified(self):
        status, _, message, _ = reports.resolve([self.key], {self.key: [case('skipped')]})
        self.assertEqual('error', status)
        self.assertIn('unverified', message)

    def test_failures_and_passes(self):
        self.assertEqual('failed', reports.resolve([self.key], {self.key: [case('failed')]})[0])
        status, counts, _, seconds = reports.resolve([self.key], {self.key: [case('passed', 1.25)]})
        self.assertEqual(('passed', 1, 1.25), (status, counts['passed'], seconds))


class DiscoveryRulesTest(unittest.TestCase):
    def test_requirements_come_from_conditions_and_environment_reads(self):
        problems = []
        tokens = inventory.needs(['EnabledIfEnvironmentVariable:DAILY_SIGNALS_TEST_DATABASE_URL'],
                                 'System.getProperty("daily.signals.v0.state")', 'x', problems)
        self.assertEqual({'pg17', 'v0-state'}, tokens)
        self.assertEqual([], problems)

    def test_unknown_environment_makes_discovery_incomplete(self):
        problems = []
        inventory.needs([], 'System.getenv("SOMETHING_NEW")', 'x', problems)
        self.assertEqual(1, len(problems))

    def test_disabled_tests_are_not_declared(self):
        self.assertIsNone(inventory.needs(['Disabled'], '', 'x', []))

    def test_surefire_selector_resolution(self):
        pool = {('radio-api', 'ro.bitboy.dailysignals.DailySignalsTest', 'a'): [],
                ('radio-api', 'ro.bitboy.dailysignals.DailySignalsTest', 'b'): [],
                ('radio-api', 'ro.bitboy.dailysignals.OtherTest', 'c'): []}
        chosen, unmatched = inventory.select_cases('DailySignalsTest#b,MissingTest', pool)
        self.assertEqual({('radio-api', 'ro.bitboy.dailysignals.DailySignalsTest', 'b')}, chosen)
        self.assertEqual(['MissingTest'], unmatched)

    def test_reactor_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, 'maven.log')
            log.write_text('[INFO] Reactor Summary for daily-signals 1.0.0:\n[INFO] \n'
                           '[INFO] radio-ingestion .................................... SUCCESS [  1.234 s]\n'
                           '[INFO] radio-editorial .................................... FAILURE [01:02 min]\n'
                           '[INFO] radio-edition ...................................... SKIPPED\n'
                           '[INFO] BUILD FAILURE\n')
            self.assertEqual({'radio-ingestion': ('SUCCESS', 1234), 'radio-editorial': ('FAILURE', 62000),
                              'radio-edition': ('SKIPPED', None)}, workspace.reactor_summary(log))


class BuildStatusTest(unittest.TestCase):
    def test_compile_failure_is_a_failed_build(self):
        status, _ = execute.build_status('FAILURE', 1, 'Failed to execute goal ...: Compilation failure')
        self.assertEqual('failed', status)

    def test_module_skipped_after_an_earlier_failure_is_an_error(self):
        status, message = execute.build_status('SKIPPED', 1, 'Plugin org.apache.maven.plugins:maven-install-plugin:3.1.4 '
                                                             'or one of its dependencies could not be resolved:')
        self.assertEqual('error', status)
        self.assertIn('maven-install-plugin', message)

    def test_resolution_failure_is_an_error_not_a_build_failure(self):
        self.assertEqual('error', execute.build_status('FAILURE', 1, 'Could not resolve dependencies')[0])
        self.assertEqual(('passed', None), execute.build_status('SUCCESS', 0, None))

    def test_first_error_skips_maven_boilerplate(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, 'maven.log')
            log.write_text('[INFO] x\n[ERROR] \n[ERROR] -> [Help 1]\n[ERROR] Plugin p could not be resolved\n')
            self.assertEqual('Plugin p could not be resolved', workspace.first_error(log))


class PrepareTest(unittest.TestCase):
    """Plan selections are checked against the inventory before anything runs."""

    def setUp(self):
        self.run = execute.Execution('plan.json', 'result.json')
        self.run.inventory = {
            'modules': {'radio-ingestion': {'compile': 'radio-ingestion:compile'},
                        'radio-persistence': {'compile': 'radio-persistence:compile'}},
            'profiles': {'pg17': {'engine': 'postgres', 'version': '17'}},
            'targets': {
                UNIT: {'kind': 'test', 'module': 'radio-ingestion', 'requires': ['radio-ingestion:test-classes']},
                DB: {'kind': 'test', 'module': 'radio-persistence', 'requires': ['radio-persistence:test-classes'],
                     'profiles': ['pg17'], 'isolation': 'database'},
                'radio-ingestion:empty': {'kind': 'suite', 'module': 'radio-ingestion', 'members': [],
                                          'requires': ['radio-ingestion:test-classes']},
            }}
        for build in ('radio-ingestion:compile', 'radio-ingestion:test-classes', 'radio-persistence:compile',
                      'radio-persistence:test-classes'):
            self.run.builds[build] = {'id': build, 'status': 'passed'}
        self.groups = {'db-1': {'id': 'db-1', 'profile': 'pg17', 'configuration': {'engine': 'postgres', 'version': '17'}}}

    def prepare(self, **row):
        selection = {'target': UNIT, 'kind': 'test', 'module': 'radio-ingestion', 'profile': 'none',
                     'requires': [], 'serviceGroup': None, 'isolation': None, **row}
        return self.run.prepare_one(0, selection, self.run.inventory['targets'], self.groups)

    def test_exact_test_resolves_to_its_case(self):
        self.assertEqual([('radio-ingestion', 'ro.bitboy.dailysignals.ExampleTest', 'works')], self.prepare()['cases'])

    def test_unknown_id(self):
        with self.assertRaisesRegex(RunnerError, 'unknown target'):
            self.prepare(target='radio-ingestion:ro.bitboy.dailysignals.NoSuchTest#nothing')

    def test_unsupported_profile(self):
        with self.assertRaisesRegex(RunnerError, 'not supported'):
            self.prepare(profile='pg17', serviceGroup='db-1', isolation='database')

    def test_database_selection_needs_a_matching_service_group(self):
        db = dict(target=DB, module='radio-persistence', profile='pg17', isolation='database')
        self.assertEqual('db-1', self.prepare(**db, serviceGroup='db-1')['group'])
        with self.assertRaisesRegex(RunnerError, 'service group'):
            self.prepare(**db, serviceGroup='db-9')

    def test_selection_matching_zero_tests(self):
        with self.assertRaisesRegex(RunnerError, 'zero tests'):
            self.prepare(target='radio-ingestion:empty', kind='suite')

    def test_failed_prerequisite_blocks_the_selection(self):
        self.run.builds['radio-ingestion:test-classes']['status'] = 'failed'
        with self.assertRaisesRegex(RunnerError, 'prerequisite build radio-ingestion:test-classes is failed'):
            self.prepare()

    def test_kind_mismatch(self):
        with self.assertRaisesRegex(RunnerError, 'do not match'):
            self.prepare(kind='suite')


class PlanDigestTest(unittest.TestCase):
    def test_digest_matches_decision_lab(self):
        self.assertEqual('44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a', digest({}))


if __name__ == '__main__':
    unittest.main()
