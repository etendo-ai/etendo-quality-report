import datetime
import unittest

import collect

NOW = datetime.datetime(2026, 12, 21, tzinfo=datetime.timezone.utc)


def measures(ncloc, blockers, criticals, majors, minors, infos, hotspots, coverage, dup, lines=0):
    return {'ncloc': ncloc, 'blocker_violations': blockers, 'critical_violations': criticals,
            'major_violations': majors, 'minor_violations': minors, 'info_violations': infos,
            'security_hotspots': hotspots, 'coverage': coverage, 'duplicated_lines_density': dup,
            'lines_to_cover': lines}


class FakeGitHub:
    def __init__(self, files, commits=None, changes=None):
        self.files = files
        self.commits = commits or {}
        self.changes = changes or {}

    def source_changes_since(self, repo, revision, branch=None):
        return self.changes.get(repo)

    def file(self, repo, path, ref=None):
        return self.files.get((repo, path, ref), self.files.get((repo, path, None)))

    def last_commit(self, repo, branch=None):
        return self.commits.get(repo)


class FakeSonar:
    host = 'https://sonar.test'

    def __init__(self, data, missing=(), analyses=None):
        self.data = data
        self.missing = missing
        self.analyses = analyses or {}

    def last_analysis(self, key, branch):
        return self.analyses.get(key, (None, None))

    def measures(self, key, branch):
        if key in self.missing:
            raise collect.HttpError(404, key)
        return self.data.get(key, {})


class CqTest(unittest.TestCase):
    def test_module_cq_matches_previous_report(self):
        cases = [
            (measures(32111, 0, 0, 0, 0, 0, 0, 40.1, 0), 88.02),
            (measures(5929, 2, 3, 100, 10, 0, 4, 23.6, 0.3), 12.77289714),
            (measures(256110, 3, 26, 74, 5, 8, 0, 86.0, 0.7), 60.55516484),
            (measures(192358, 0, 2, 56, 44, 1, 3, 88.4, 0.6), 35.6829182),
        ]
        for values, expected in cases:
            self.assertAlmostEqual(collect.calc_module_cq(values)[0], expected, places=4)

    def test_system_cq_matches_previous_report(self):
        modules = [{'cq': 60.55516484, 'kloc': 256.11}, {'cq': 35.6829182, 'kloc': 192.358}]
        self.assertAlmostEqual(collect.calc_system_cq(modules), 48.26492496, places=4)

    def test_system_cq_without_code(self):
        self.assertIsNone(collect.calc_system_cq([{'cq': 50, 'kloc': 0}]))

    def test_weighted_coverage(self):
        modules = [{'measures': {'coverage': 80, 'lines_to_cover': 300}},
                   {'measures': {'coverage': 20, 'lines_to_cover': 100}}]
        self.assertAlmostEqual(collect.weighted_coverage(modules), 65.0)


class ParseTest(unittest.TestCase):
    def test_extra_modules_with_branches(self):
        modules = collect.parse_extra_modules(
            'git@github.com:etendo-ai/com.a.git,git@github.com:etendo-ai/org.b.git\n',
            'com.a=main\n# comment\norg.c=master\n')
        self.assertEqual([(m['module'], m['repo'], m['branch']) for m in modules],
                         [('com.a', 'etendo-ai/com.a', 'main'), ('org.b', 'etendo-ai/org.b', None)])

    def test_properties(self):
        self.assertEqual(collect.parse_properties('# x\nsonar.projectKey = k_1\nbad line\n'),
                         {'sonar.projectKey': 'k_1'})


class MeasureTest(unittest.TestCase):
    project = {'module': 'com.a', 'repo': 'etendo-ai/com.a', 'label': 'com.a'}

    def test_reasons_when_not_measured(self):
        cases = [
            ({}, FakeSonar({}), 'Sin sonar-project.properties'),
            ({('etendo-ai/com.a', 'sonar-project.properties', None): 'x=1'}, FakeSonar({}),
             'sonar-project.properties sin sonar.projectKey'),
            ({('etendo-ai/com.a', 'sonar-project.properties', None): 'sonar.projectKey=k'},
             FakeSonar({}, missing=('k',)), 'El proyecto o la rama no existe en Sonar'),
            ({('etendo-ai/com.a', 'sonar-project.properties', None): 'sonar.projectKey=k'},
             FakeSonar({'k': {}}), 'Sin análisis en Sonar'),
        ]
        for files, sonar, reason in cases:
            entry = collect.measure(self.project, 'main', 'extra_module', FakeGitHub(files), sonar)
            self.assertFalse(entry['analyzed'])
            self.assertEqual(entry['reason'], reason)

    def test_branch_properties_fall_back_to_default_branch(self):
        github = FakeGitHub({('etendo-ai/com.a', 'sonar-project.properties', None): 'sonar.projectKey=k'})
        entry = collect.measure(self.project, 'main', 'extra_module', github,
                                FakeSonar({'k': measures(1000, 0, 0, 0, 0, 0, 0, 50, 0)}))
        self.assertTrue(entry['analyzed'])
        self.assertEqual(entry['key'], 'k')


class SonarFormatTest(unittest.TestCase):
    def test_new_code_period_values_and_quality_gate(self):
        parsed = collect.parse_measures([
            {'metric': 'coverage', 'value': '23.6'},
            {'metric': 'alert_status', 'value': 'ERROR'},
            {'metric': 'new_coverage', 'period': {'index': 1, 'value': '22.9'}},
            {'metric': 'new_violations', 'period': {'index': 1, 'value': '1'}},
            {'metric': 'new_lines_to_cover'},
        ])
        self.assertEqual(parsed, {'coverage': 23.6, 'quality_gate_failed': 1.0, 'alert_status': 'ERROR',
                                  'new_coverage': 22.9, 'new_violations': 1.0})
        self.assertEqual(collect.parse_measures([{'metric': 'alert_status', 'value': 'OK'}])['quality_gate_failed'], 0.0)

    def test_parse_time_formats(self):
        expected = datetime.datetime(2026, 12, 8, 11, 32, 41, tzinfo=datetime.timezone.utc)
        self.assertEqual(collect.parse_time('2026-12-08T11:32:41+0000'), expected)
        self.assertEqual(collect.parse_time('2026-12-08T11:32:41Z'), expected)
        self.assertIsNone(collect.parse_time(None))


class FreshnessTest(unittest.TestCase):
    project = {'module': 'com.a', 'repo': 'etendo-ai/com.a', 'label': 'com.a'}
    files = {('etendo-ai/com.a', 'sonar-project.properties', None): 'sonar.projectKey=k'}

    def entry(self, analyzed, committed, revision=None, changes=None):
        sonar = FakeSonar({'k': measures(1000, 0, 0, 0, 0, 0, 0, 50, 0)}, analyses={'k': (analyzed, revision)})
        github = FakeGitHub(self.files, {'etendo-ai/com.a': committed},
                            {'etendo-ai/com.a': changes} if changes is not None else None)
        return collect.measure(self.project, 'master', 'extra_module', github, sonar, now=NOW)

    def test_source_changes_after_analyzed_revision_are_stale(self):
        changes = {'files': ['src/A.java', 'src/B.java'], 'lastCommit': datetime.datetime(2026, 12, 17, tzinfo=datetime.timezone.utc)}
        entry = self.entry(datetime.datetime(2026, 12, 8, tzinfo=datetime.timezone.utc), None, 'abc', changes)
        self.assertAlmostEqual(entry['unanalyzedCommitDays'], 9)
        self.assertEqual(entry['unanalyzedFiles'], 2)
        self.assertIn('2 archivos', entry['reason'])

    def test_ci_only_changes_after_analyzed_revision_are_fresh(self):
        entry = self.entry(datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc),
                           datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc), 'abc',
                           {'files': [], 'lastCommit': None})
        self.assertEqual(entry['unanalyzedCommitDays'], 0)
        self.assertFalse(collect.is_stale(entry))

    def test_ci_only_paths(self):
        self.assertTrue(all(collect.is_ci_only(p) for p in
                            ['.github/workflows/branch-sync.yml', '.githooks/pre-push', 'README.md', 'ci/Jenkinsfile',
                             'jenkinsExtraModules.txt']))
        self.assertFalse(any(collect.is_ci_only(p) for p in ['src/A.java', 'build.gradle', 'src-db/x.xml']))

    def test_commit_after_analysis_is_stale(self):
        entry = self.entry(datetime.datetime(2026, 12, 8, tzinfo=datetime.timezone.utc),
                           datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc))
        self.assertAlmostEqual(entry['unanalyzedCommitDays'], 12)
        self.assertAlmostEqual(entry['analysisAgeDays'], 13)
        self.assertTrue(collect.is_stale(entry))
        self.assertIn('12 días', entry['reason'])

    def test_old_analysis_without_new_commits_is_fresh(self):
        entry = self.entry(datetime.datetime(2026, 6, 1, tzinfo=datetime.timezone.utc),
                           datetime.datetime(2026, 5, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual(entry['unanalyzedCommitDays'], 0)
        self.assertFalse(collect.is_stale(entry))
        self.assertNotIn('reason', entry)

    def test_missing_dates_are_not_stale(self):
        entry = self.entry(None, None)
        self.assertNotIn('unanalyzedCommitDays', entry)
        self.assertFalse(collect.is_stale(entry))


class MonitorTest(unittest.TestCase):
    def test_monitors_are_tagged_and_notify(self):
        definitions = collect.monitors('@slack-qa')
        self.assertEqual(len(definitions), 8)
        self.assertEqual(len({d['name'] for d in definitions}), 8)
        for d in definitions:
            self.assertIn(collect.MANAGED_TAG, d['tags'])
            self.assertTrue(d['message'].endswith('@slack-qa'))
        silent = next(d for d in definitions if 'dejó de publicar' in d['name'])
        self.assertTrue(silent['options']['notify_no_data'])

    def test_monitors_without_handle(self):
        self.assertFalse(any(d['message'].endswith('\n') for d in collect.monitors()))


class ReportTest(unittest.TestCase):
    def report(self):
        files = {
            ('etendo-ai/com.etendoerp.go', 'jenkinsExtraModules.txt', 'main'):
                'git@github.com:etendo-ai/com.x.git,git@github.com:etendo-ai/com.y.git',
            ('etendo-ai/com.etendoerp.go', 'jenkinsExtraModulesBranches.txt', 'main'): 'com.x=master',
            ('etendo-ai/com.x', 'sonar-project.properties', None): 'sonar.projectKey=x',
        }
        projects = collect.CORE_PROJECTS + collect.ETENDO_CORE_PROJECTS
        for project in projects:
            files[(project['repo'], 'sonar-project.properties', None)] = f'sonar.projectKey={project["module"]}'
        data = {p['module']: measures(10000, 0, 0, 0, 0, 0, 0, 80, 0, 1000) for p in projects}
        data['x'] = measures(2000, 0, 0, 0, 0, 0, 0, 20, 0, 500)
        return collect.collect(FakeGitHub(files), FakeSonar(data))

    def test_scopes_use_reference_branch_for_core(self):
        report = self.report()
        self.assertEqual(report['system']['core']['modules'], len(collect.CORE_PROJECTS))
        self.assertEqual(report['system']['extra_modules']['modules'], 1)
        self.assertEqual(report['system']['etendo_core']['modules'], 1)
        self.assertEqual(report['system']['all']['modules'], len(collect.CORE_PROJECTS) + 2)
        self.assertAlmostEqual(report['system']['all']['coverage'], (4000 * 80 + 500 * 20) / 4500)

    def test_series_and_dashboard(self):
        report = self.report()
        series = collect.to_series(report, 1700000000)
        names = {s['metric'] for s in series}
        self.assertIn('etendo.quality.system.cq', names)
        self.assertIn('etendo.quality.module.cq_security', names)
        self.assertIn('etendo.quality.stale_modules', names)
        self.assertIn('etendo.quality.quality_gate_failed_modules', names)
        unanalyzed = [s for s in series if s['metric'] == 'etendo.quality.unanalyzed_modules']
        self.assertEqual(unanalyzed[0]['points'][0]['value'], 1.0)
        self.assertTrue(all(s['type'] == collect.GAUGE and 'product:etendo' in s['tags'] for s in series))
        self.assertEqual(collect.counts(report), '10 módulos/ramas: 9 medidos, 1 sin medir, '
                         '0 con código sin analizar, 0 con el quality gate en rojo')
        board = collect.dashboard(report)
        self.assertEqual(board['title'], collect.DASHBOARD_TITLE)
        self.assertIn('com.y', board['widgets'][-1]['definition']['content'])
        tables = [w for w in board['widgets'] if w['definition']['type'] == 'query_table']
        self.assertEqual(len(tables), 5)
        queries = [w['definition']['requests'][0]['queries'][0]['query'] for w in tables]
        self.assertIn('group:core,branch:main', queries[0])
        self.assertIn('group:core,branch:develop', queries[1])
        self.assertIn('{product:etendo,group:etendo_core}', queries[2])
        stale = tables[0]['definition']['requests'][0]['formulas'][-1]
        self.assertEqual(stale['conditional_formats'],
                         [{'comparator': '>', 'value': collect.STALE_COMMIT_DAYS, 'palette': 'white_on_red'}])
        self.assertTrue(all(w['layout']['width'] == 12 for w in tables))
        cells = [(x, y) for w in board['widgets'] for l in [w['layout']]
                 for x in range(l['x'], l['x'] + l['width']) for y in range(l['y'], l['y'] + l['height'])]
        self.assertEqual(len(cells), len(set(cells)), 'widgets overlap')
        self.assertLess(max(x for x, _ in cells), 12)
        self.assertTrue(all(len(w['definition']['requests'][0]['queries']) <= 6 for w in tables))


if __name__ == '__main__':
    unittest.main()
