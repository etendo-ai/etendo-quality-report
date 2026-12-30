import datetime
import os
import tempfile
import unittest
from unittest import mock

import collect
import new_issues

NOW = datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc)
PROJECT = {'module': 'm', 'repo': 'o/m', 'label': 'M', 'branch': 'develop'}


def issue(key, severity='CRITICAL', kind='CODE_SMELL', path='src/A.java'):
    return {'key': key, 'rule': 'java:S1', 'severity': severity, 'type': kind, 'message': f'msg {key}', 'path': path, 'line': 7}


class FakeGitHub:
    def file(self, repo, path, ref=None):
        return 'sonar.projectKey=pk'

    def api(self, path):
        if '/pulls' in path:
            pull = {'user': {'login': 'dev'}, 'html_url': 'https://gh/pr', 'merged_at': '2026-12-28T00:00:00Z'}
            return [{**pull, 'number': 9, 'base': {'ref': 'main'}}, {**pull, 'number': 5, 'base': {'ref': 'develop'}}]
        return [{'sha': 'abc'}]


class FakeSonar:
    def __init__(self, issues, fail=False, closed=()):
        self.issues, self.fail, self.closed_messages = issues, fail, closed

    def closed(self, *_):
        if self.closed_messages is None:
            raise collect.HttpError(500, 'x')
        return list(self.closed_messages)

    def recent(self, key, branch, since):
        if self.fail:
            raise collect.HttpError(500, 'x')
        return self.issues

    def link(self, project, branch, i):
        return f'https://sonar/{i["key"]}'


def run(issues, state, weekly=False, fail=False, closed=()):
    with mock.patch('builtins.print'):
        return new_issues.find_new(FakeGitHub(), FakeSonar(issues, fail, closed), [PROJECT], state, weekly, NOW)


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

    def test_a_moved_issue_is_not_told_nor_later(self):
        state = run([], {})[2]
        daily, _, state, _ = run([issue('b')], state, closed=['msg b'])
        self.assertEqual(daily, [])
        self.assertEqual(run([issue('b')], state)[0], [])

    def test_a_closed_issue_explains_only_one_new(self):
        same = [{**issue(k), 'message': 'same'} for k in ('a', 'b')]
        self.assertEqual(len(run(same, run([], {})[2], closed=['same'])[0]), 1)

    def test_a_moved_issue_that_got_worse_is_told(self):
        self.assertEqual(len(run([issue('b')], run([], {})[2], closed=['other message'])[0]), 1)

    def test_when_the_closed_ones_cannot_be_read_it_is_told(self):
        self.assertEqual(len(run([issue('b')], run([], {})[2], closed=None)[0]), 1)

    def test_only_recently_closed_issues_count(self):
        sonar = new_issues.SonarIssues('https://s', 't')
        closed = [{'message': 'old', 'closeDate': '2026-12-01T00:00:00+0000'},
                  {'message': 'recent', 'closeDate': '2026-12-28T00:00:00+0000'}]
        with mock.patch.object(sonar, 'pages', return_value=closed):
            self.assertEqual(sonar.closed('pk', 'develop', 'java:S1', 'A.java', NOW - datetime.timedelta(days=3)),
                             ['recent'])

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
        body = new_issues.event('daily', daily, '@qa')['data']['attributes']
        self.assertIn('[#5](https://gh/pr) de dev', body['message'])
        self.assertIn('A.java:7', body['message'])
        self.assertIn('@qa', body['message'])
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

    NEWS = [{**issue('a'), 'label': 'M', 'branch': 'develop', 'url': 'https://sonar/a', 'pr': None}]

    def test_the_link_filters_by_the_issue(self):
        link = new_issues.SonarIssues('https://s', 't').link('pk', 'develop', issue('a'))
        self.assertEqual(link, 'https://s/project/issues?id=pk&branch=develop&issues=a&open=a')

    def test_event_follows_the_v2_format(self):
        body = new_issues.event('daily', self.NEWS, '@qa', 1, NOW)
        self.assertEqual(body['data']['type'], 'event')
        attributes = body['data']['attributes']
        self.assertEqual((attributes['category'], attributes['attributes']['status']), ('alert', 'warn'))
        self.assertEqual(attributes['aggregation_key'], 'etendo-quality-daily-20261229000000-1')

    def main(self, http):
        """Runs main with a new issue; returns (URLs called, bodies, whether the state was saved)."""
        env = {'SONAR_HOST_URL': 'https://s', 'SONAR_TOKEN': 't', 'GITHUB_TOKEN': 't', 'DD_API_KEY': 'k',
               'DD_NOTIFY': '@qa'}
        calls = []

        def fake(method, url, headers=None, body=None, timeout=60):
            calls.append((url, body))
            return http(url)

        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(collect, 'http', fake), mock.patch('builtins.print'), \
                mock.patch.object(new_issues, 'projects', return_value=[]), \
                mock.patch.object(new_issues, 'find_new', return_value=(self.NEWS, [], {'m': {}}, [])):
            state = os.path.join(folder, 'state.json')
            try:
                new_issues.main(['--state', state])
                error = None
            except collect.HttpError as caught:
                error = caught
            return calls, error, os.path.exists(state)

    def test_a_sent_notice_saves_the_state(self):
        calls, error, saved = self.main(lambda url: '')
        self.assertEqual([url for url, _ in calls], ['https://event-management-intake.datadoghq.eu/api/v2/events',
                                                     'https://api.datadoghq.eu/api/v2/series'])
        self.assertEqual(calls[1][1]['series'][0]['points'][0]['value'], 0)
        self.assertTrue(saved and error is None)

    def test_a_rejected_notice_is_retried_and_feeds_the_monitor(self):
        def reject_events(url):
            if url.endswith('/events'):
                raise collect.HttpError(403, url)
            return ''
        calls, error, saved = self.main(reject_events)
        self.assertEqual(error.status, 403)
        self.assertFalse(saved)
        series = calls[-1][1]['series'][0]
        self.assertEqual((series['metric'], series['points'][0]['value']), (collect.ALERTS_FAILED_METRIC, 1))

    def test_without_the_metric_a_sent_notice_is_not_repeated(self):
        def reject_series(url):
            if url.endswith('/series'):
                raise collect.HttpError(500, url)
            return ''
        _, error, saved = self.main(reject_series)
        self.assertTrue(saved and error is None)


if __name__ == '__main__':
    unittest.main()
