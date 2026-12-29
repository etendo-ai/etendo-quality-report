import datetime
import unittest

import collect
import new_issues

NOW = datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc)
PROJECT = {'module': 'm', 'repo': 'o/m', 'label': 'M', 'branch': 'develop'}


def issue(key, severity='CRITICAL', kind='CODE_SMELL', path='src/A.java'):
    return {'key': key, 'severity': severity, 'type': kind, 'message': f'msg {key}', 'path': path, 'line': 7}


class FakeGitHub:
    def file(self, repo, path, ref=None):
        return 'sonar.projectKey=pk'

    def api(self, path):
        if '/pulls' in path:
            pull = {'user': {'login': 'dev'}, 'html_url': 'https://gh/pr', 'merged_at': '2026-12-28T00:00:00Z'}
            return [{**pull, 'number': 9, 'base': {'ref': 'main'}}, {**pull, 'number': 5, 'base': {'ref': 'develop'}}]
        return [{'sha': 'abc'}]


class FakeSonar:
    def __init__(self, issues, fail=False):
        self.issues, self.fail = issues, fail

    def recent(self, key, branch, since):
        if self.fail:
            raise collect.HttpError(500, 'x')
        return self.issues

    def link(self, project, branch, i):
        return f'https://sonar/{i["key"]}'


def run(issues, state, weekly=False, fail=False):
    return new_issues.find_new(FakeGitHub(), FakeSonar(issues, fail), [PROJECT], state, weekly, NOW)


class NewIssuesTest(unittest.TestCase):
    def test_first_run_is_only_a_baseline(self):
        daily, weekly, state, _ = run([issue('a')], {}, weekly=True)
        self.assertEqual((daily, weekly), ([], []))
        self.assertIn('m@develop', state)

    def test_a_fixed_issue_does_not_hide_a_new_one(self):
        state = run([issue('a')], {})[2]
        daily = run([issue('b')], state)[0]
        self.assertEqual([i['key'] for i in daily], ['b'])

    def test_each_issue_is_told_once(self):
        state = run([issue('a')], {})[2]
        state = run([issue('a'), issue('b')], state)[2]
        self.assertEqual(run([issue('a'), issue('b')], state)[0], [])

    def test_majors_wait_for_the_weekly_summary(self):
        state = run([], {})[2]
        daily, weekly, state, _ = run([issue('m', 'MAJOR')], state)
        self.assertEqual((daily, weekly), ([], []))
        daily, weekly, state, _ = run([issue('m', 'MAJOR')], state, weekly=True)
        self.assertEqual(([], ['m']), (daily, [i['key'] for i in weekly]))
        self.assertEqual(run([issue('m', 'MAJOR')], state, weekly=True)[1], [])

    def test_bugs_are_told_whatever_their_severity(self):
        state = run([], {})[2]
        self.assertEqual(len(run([issue('b', 'MINOR', 'BUG')], state)[0]), 1)

    def test_a_failed_read_keeps_the_state(self):
        state = run([issue('a')], {})[2]
        daily, _, after, failed = run([], state, fail=True)
        self.assertEqual((daily, after, failed), ([], state, ['m']))

    def test_message_has_the_pull_request_of_the_branch(self):
        daily = run([issue('b')], run([], {})[2])[0]
        body = new_issues.event('daily', daily, '@qa')
        self.assertIn('[#5](https://gh/pr) de dev', body['text'])
        self.assertIn('A.java:7', body['text'])
        self.assertIn('@qa', body['text'])
        self.assertEqual(body['title'], '[Calidad] 1 issue nuevo en Sonar (1 módulo)')

    def test_long_lists_are_cut(self):
        daily = run([issue(f'{n:02}' + 'x' * 100) for n in range(40)], run([], {})[2])[0]
        text = new_issues.message(daily, '@qa')
        self.assertLess(len(text), 4000)
        self.assertRegex(text, r'Y \d+ más\.\n\n@qa')

    def test_state_has_no_sonar_keys(self):
        self.assertNotIn('secret-key', str(run([issue('secret-key')], {})[2]))

    TEAM = new_issues.parse_team('{"Ana": {"mail": "ana@x", "pm": "pm@x"}, "Leo": {"mail": "leo@x"}}')

    @staticmethod
    def by(author, committer=None):
        return {**issue(author), 'pr': {'author': author, 'committer': committer}}

    def test_each_developer_gets_only_their_own(self):
        ana, leo, other = self.by('ana'), self.by('Leo'), self.by('stranger')
        nobody = {**issue('n'), 'pr': None}
        every = [ana, leo, other, nobody]
        self.assertEqual(new_issues.deliveries('daily', every, '@qa', self.TEAM),
                         [(every, '@qa'), ([ana], '@ana@x @pm@x'), ([leo], '@leo@x')])

    def test_the_weekly_summary_goes_to_the_pm(self):
        every = [self.by('ana'), self.by('leo')]
        self.assertEqual(new_issues.deliveries('weekly', every, '@qa', self.TEAM),
                         [(every, '@qa'), ([every[0]], '@pm@x')])

    def test_the_pull_request_of_a_bot_uses_who_wrote_the_commit(self):
        self.assertEqual(new_issues.developer(self.by('bot', 'Ana'), self.TEAM)['mail'], 'ana@x')

    def test_without_a_team_there_is_one_message(self):
        self.assertEqual(len(new_issues.deliveries('daily', [self.by('ana')], '@qa', new_issues.parse_team(''))), 1)

    def test_a_wrong_team_does_not_show_its_content(self):
        for text in ('{"a": "secret@x"}', 'secret@x', '["secret@x"]'):
            with self.assertRaises(SystemExit) as error:
                new_issues.parse_team(text)
            self.assertNotIn('secret', str(error.exception))


if __name__ == '__main__':
    unittest.main()
