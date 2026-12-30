#!/usr/bin/env python3
"""Tells which Sonar issues are really new since the previous run, with the pull request that brought them.

It compares issue by issue (not totals) against the keys seen before, so a fixed issue does not hide a new one.
A project seen for the first time only sets the baseline: it never notifies the issues it already had."""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import sys
import urllib.parse

import collect

DAILY_SEVERITIES = ('BLOCKER', 'CRITICAL')
DAILY_TYPES = ('BUG', 'VULNERABILITY')
WATCHED_BRANCH = 'develop'
WINDOW_DAYS = 30
MOVED_DAYS = {'daily': 3, 'weekly': 8}  # How far back a closed issue can explain a new one
MAX_TEXT = 3800  # Datadog cuts an event at 4000 characters
READERS = 5
SEVERITY_ORDER = ['HOTSPOT', 'BLOCKER', 'CRITICAL', 'MAJOR', 'MINOR', 'INFO']


def fingerprint(key):
    """The state lives in the cache of a public repo: keep hashes, not Sonar keys."""
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def is_daily(issue):
    return (issue['severity'] in DAILY_SEVERITIES + ('HOTSPOT',)) or issue['type'] in DAILY_TYPES


class SonarIssues(collect.Sonar):
    def pages(self, path, field, query):
        page, found = 1, []
        while True:
            url = f'{self.host}{path}?{urllib.parse.urlencode({**query, "ps": 500, "p": page})}'
            data = json.loads(collect.http('GET', url, self.headers))
            found += data.get(field, [])
            if page * 500 >= min(data.get('paging', {}).get('total', 0), 10000):
                return found
            page += 1

    def recent(self, key, branch, since):
        query = {'componentKeys': key, 'resolved': 'false', 'createdAfter': since.strftime('%Y-%m-%d'),
                 'severities': 'BLOCKER,CRITICAL,MAJOR'}
        minor_bugs = {**query, 'severities': 'MINOR,INFO', 'types': ','.join(DAILY_TYPES)}
        hotspots = {'projectKey': key, 'status': 'TO_REVIEW'}
        if branch:
            for q in (query, minor_bugs, hotspots):
                q['branch'] = branch
        issues = self.pages('/api/issues/search', 'issues', query) + \
            self.pages('/api/issues/search', 'issues', minor_bugs)
        found = [{'key': i['key'], 'rule': i['rule'], 'severity': i['severity'], 'type': i['type'], 'message': i['message'],
                  'path': i['component'].split(':', 1)[-1], 'line': i.get('line')} for i in issues]
        for h in self.pages('/api/hotspots/search', 'hotspots', hotspots):
            if collect.parse_time(h['creationDate']) >= since:
                found.append({'key': h['key'], 'severity': 'HOTSPOT', 'type': 'SECURITY_HOTSPOT',
                              'message': h['message'], 'path': h['component'].split(':', 1)[-1],
                              'line': h.get('line')})
        return found

    def closed(self, key, branch, rule, path, since):
        """The messages of the issues of a rule closed in a file since a date."""
        query = {'componentKeys': key, 'rules': rule, 'files': path, 'resolutions': 'FIXED', 'statuses': 'CLOSED'}
        if branch:
            query['branch'] = branch
        return [i['message'] for i in self.pages('/api/issues/search', 'issues', query)
                if i.get('closeDate') and collect.parse_time(i['closeDate']) >= since]

    def link(self, project, branch, issue):
        query = {'id': project}
        if branch:
            query['branch'] = branch
        if issue['severity'] == 'HOTSPOT':
            return f'{self.host}/security_hotspots?{urllib.parse.urlencode({**query, "hotspots": issue["key"]})}'
        # "open" alone shows an empty page in big projects: "issues" makes Sonar look for only this one.
        return f'{self.host}/project/issues?{urllib.parse.urlencode({**query, "issues": issue["key"], "open": issue["key"]})}'


def pull_request(github, repo, branch, path):
    """The last pull request that touched the file. Sonar's author is whoever wrote the line, which may be years old."""
    query = {'path': path, 'per_page': 1}
    if branch:
        query['sha'] = branch
    commits = github.api(f'{repo}/commits?{urllib.parse.urlencode(query)}')
    if not commits:
        return None
    pulls = [p for p in github.api(f'{repo}/commits/{commits[0]["sha"]}/pulls') or [] if p.get('merged_at')]
    pulls.sort(key=lambda p: (p['base']['ref'] != branch, p['merged_at']))
    if not pulls:
        return None
    return {'number': pulls[0]['number'], 'author': pulls[0]['user']['login'], 'url': pulls[0]['html_url'],
            'committer': (commits[0].get('author') or {}).get('login')}


def projects(github):
    core = [{**p, 'branch': WATCHED_BRANCH} for p in collect.CORE_PROJECTS + collect.ETENDO_CORE_PROJECTS]
    extras = collect.parse_extra_modules(
        github.file(collect.GO_REPO, collect.EXTRA_MODULES_FILE, collect.GO_REF),
        github.file(collect.GO_REPO, collect.EXTRA_BRANCHES_FILE, collect.GO_REF))
    return core + extras


def read(github, sonar, project, since):
    """(Sonar key, recent issues); the key is None without a Sonar project and the issues None if it cannot be read."""
    try:
        properties = github.file(project['repo'], 'sonar-project.properties', project['branch'])
        key = collect.parse_properties(properties).get('sonar.projectKey') if properties else None
        return key, sonar.recent(key, project['branch'], since) if key else []
    except (collect.HttpError, OSError):
        return '', None


def drop_moved(sonar, issues, since):
    """Leaves out old issues with a new key: renaming or moving code closes the issue and opens the same one.

    Each closed issue explains only one new issue, so a real increase is still told."""
    closed, kept = {}, []
    for issue in issues:
        if not issue.get('rule'):  # Hotspots
            kept.append(issue)
            continue
        place = (issue['project'], issue['branch'], issue['rule'], issue['path'])
        if place not in closed:
            try:
                closed[place] = sonar.closed(*place, since)
            except (collect.HttpError, OSError):
                closed[place] = []  # In doubt, tell it
        if issue['message'] in closed[place]:
            closed[place].remove(issue['message'])
        else:
            kept.append(issue)
    return kept


def find_new(github, sonar, watched, state, weekly, now):
    """Returns the new issues and the next state. The state of a project that cannot be read is kept as it was."""
    since = now - datetime.timedelta(days=WINDOW_DAYS)
    next_state, daily_news, weekly_news, failed = dict(state), [], [], []
    with concurrent.futures.ThreadPoolExecutor(READERS) as pool:
        results = list(pool.map(lambda p: read(github, sonar, p, since), watched))
    for project, (key, issues) in zip(watched, results):
        name, branch = project['module'], project['branch']
        if issues is None:
            failed.append(name)
            continue
        if not key:
            continue
        slot = f'{name}@{branch or "default"}'
        seen = state.get(slot)
        prints = {i['key']: fingerprint(i['key']) for i in issues}
        if seen is None:
            next_state[slot] = {'daily': sorted(prints.values()), 'weekly': sorted(prints.values())}
            continue
        known = set(seen['daily'])
        told = set(seen['weekly'])
        entry = {'label': project['label'], 'repo': project['repo'], 'branch': branch, 'project': key}
        daily_news += [{**entry, **i} for i in issues if is_daily(i) and prints[i['key']] not in known]
        if weekly:
            weekly_news += [{**entry, **i} for i in issues if not is_daily(i) and prints[i['key']] not in told]
        next_state[slot] = {'daily': sorted(prints.values()),
                            'weekly': sorted(prints.values()) if weekly else seen['weekly']}
    found = len(daily_news) + len(weekly_news)
    daily_news = drop_moved(sonar, daily_news, now - datetime.timedelta(days=MOVED_DAYS['daily']))
    weekly_news = drop_moved(sonar, weekly_news, now - datetime.timedelta(days=MOVED_DAYS['weekly']))
    print(f'{found - len(daily_news) - len(weekly_news)} viejos movidos o renombrados, sin avisar')
    pulls = {}
    for issue in daily_news + weekly_news:
        issue['url'] = sonar.link(issue['project'], issue['branch'], issue)
        place = (issue['repo'], issue['branch'], issue['path'])
        if place not in pulls:
            pulls[place] = pull_request(github, *place)
        issue['pr'] = pulls[place]
    return daily_news, weekly_news, next_state, failed


def message(issues, notify=''):
    issues = sorted(issues, key=lambda i: (i['label'], SEVERITY_ORDER.index(i['severity']), i['path']))
    room = MAX_TEXT - len(notify) - 40
    lines, label, listed = [], None, 0
    for i in issues:
        head = f'\n**{i["label"]}** ({i["branch"] or "default"})\n\n' if i['label'] != label else ''
        where = i['path'].rsplit('/', 1)[-1] + (f':{i["line"]}' if i['line'] else '')
        pr = f' · PR probable [#{i["pr"]["number"]}]({i["pr"]["url"]}) de {i["pr"]["author"]}' if i['pr'] else ''
        line = f'{head}- **{i["severity"].capitalize()}** `{where}`: {i["message"][:140]} · [Ver en Sonar]({i["url"]}){pr}'
        if sum(len(text) + 1 for text in lines) + len(line) > room:
            break
        label = i['label']
        lines.append(line)
        listed += 1
    if len(issues) > listed:
        lines.append(f'\nY {len(issues) - listed} más.')
    text = '\n'.join(lines).strip() + (f'\n\n{notify}' if notify else '')
    return f'%%% \n{text}\n %%%'


def event(kind, issues, notify='', number=0, now=None):
    """The body for the v2 events API. The key has the date: Datadog merges the alerts that share one."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    modules = len({i['label'] for i in issues})
    noun = 'issue nuevo' if len(issues) == 1 else 'issues nuevos'
    title = {'daily': f'[Calidad] {len(issues)} {noun} en Sonar',
             'weekly': f'[Calidad] Resumen semanal: {len(issues)} {noun} Major'}[kind]
    return {'data': {'type': 'event', 'attributes': {
        'title': f'{title} ({modules} {"módulo" if modules == 1 else "módulos"})',
        'message': message(issues, notify),
        'category': 'alert', 'integration_id': 'custom-events',
        'attributes': {'status': 'warn', 'priority': '3' if kind == 'daily' else '5'},
        'aggregation_key': f'etendo-quality-{kind}-{now:%Y%m%d%H%M%S}-{number}',
        'tags': collect.BASE_TAGS + [collect.MANAGED_TAG, f'kind:new-issues-{kind}']}}}


def send(site, api_key, body):
    collect.http('POST', f'https://event-management-intake.{site}/api/v2/events', {'DD-API-KEY': api_key}, body)


def report_result(env, failed):
    """Feeds the monitor that tells when these notices cannot be sent."""
    if not env.get('DD_API_KEY'):
        return
    # Never raises: a failed run does not save the state and would tell the same issues again.
    timestamp = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    series = [{'metric': collect.ALERTS_FAILED_METRIC, 'type': collect.GAUGE, 'tags': collect.BASE_TAGS,
               'points': [{'timestamp': timestamp, 'value': int(failed)}]}]
    try:
        collect.Datadog(env.get('DD_SITE') or 'datadoghq.eu', env['DD_API_KEY']).send(series)
    except (collect.HttpError, OSError) as error:
        print(f'::warning::No se pudo registrar en Datadog el resultado de los avisos: {type(error).__name__}')


def parse_team(text):
    """{GitHub user: {"mail": ..., "pm": ...}}, with the users in lower case. The pm is optional."""
    if not (text or '').strip():
        return {}
    try:
        return {login.lower(): {'mail': dev['mail'], 'pm': dev.get('pm')} for login, dev in json.loads(text).items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        # Without the cause: the log is public and it could show an address.
        raise SystemExit('DD_NOTIFY_TEAM is not valid: {"github-user": {"mail": "...", "pm": "..."}}') from None


def developer(issue, team):
    """Who opened the pull request or, when it was a bot or someone out of the team, who wrote the commit."""
    pr = issue['pr'] or {}
    for login in (pr.get('author'), pr.get('committer')):
        if login and login.lower() in team:
            return team[login.lower()]
    return None


def deliveries(kind, issues, notify, team):
    """[(issues, recipients)]: everything to DD_NOTIFY and, apart, to each developer and their PM only their own.

    The weekly summary goes to the PMs, not to the developers."""
    groups = {}
    for issue in issues:
        dev = developer(issue, team)
        if dev:
            mails = (dev['mail'], dev['pm']) if kind == 'daily' else (dev['pm'],)
            target = ' '.join(f'@{mail}' for mail in dict.fromkeys(mails) if mail)
            if target:
                groups.setdefault(target, []).append(issue)
    return [(issues, notify)] + [(own, target) for target, own in groups.items()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', default='issues-state.json')
    parser.add_argument('--dry-run', action='store_true', help='Do not send anything nor save the state')
    parser.add_argument('--weekly', action='store_true', help='Also send the weekly summary (default: on Mondays)')
    parser.add_argument('--verbose', action='store_true', help='Print the messages (keep it out of public logs)')
    args = parser.parse_args(argv)
    env = os.environ
    try:
        result = run(args, env)
    except (Exception, SystemExit):
        if not args.dry_run:
            report_result(env, failed=True)
        raise
    if not args.dry_run:
        report_result(env, failed=False)
    return result


def run(args, env):
    needed = ['SONAR_HOST_URL', 'SONAR_TOKEN', 'GITHUB_TOKEN'] + ([] if args.dry_run else ['DD_API_KEY'])
    missing = [k for k in needed if not env.get(k)]
    if missing:
        raise SystemExit(f'Missing environment variables: {", ".join(missing)}')
    team = parse_team(env.get('DD_NOTIFY_TEAM'))
    state = {}
    if os.path.exists(args.state):
        with open(args.state) as file:
            state = json.load(file)
    now = datetime.datetime.now(datetime.timezone.utc)
    github = collect.GitHub(env['GITHUB_TOKEN'])
    sonar = SonarIssues(env['SONAR_HOST_URL'], env['SONAR_TOKEN'])
    daily, weekly, next_state, failed = find_new(github, sonar, projects(github), state,
                                                 args.weekly or now.weekday() == 0, now)
    print(f'{len(daily)} nuevos para avisar, {len(weekly)} para el resumen semanal, '
          f'{len(next_state)} proyectos seguidos, {len(failed)} sin poder leer')
    unsent = 0
    for kind, issues in (('daily', daily), ('weekly', weekly)):
        if not issues:
            continue
        for number, (own, target) in enumerate(deliveries(kind, issues, env.get('DD_NOTIFY', ''), team)):
            body = event(kind, own, target, number, now)
            if args.verbose:
                print(f'\n=== {body["data"]["attributes"]["title"]}\n{body["data"]["attributes"]["message"]}')
            if args.dry_run:
                continue
            try:
                send(env.get('DD_SITE') or 'datadoghq.eu', env['DD_API_KEY'], body)
            except (collect.HttpError, OSError):
                if number == 0:
                    raise  # Nobody was told: keep the state so that the next run tries again
                unsent += 1
    if unsent:
        print(f'::warning::{unsent} avisos personales no se pudieron enviar; el aviso general sí salió')
    if not args.dry_run:
        with open(args.state, 'w') as file:
            json.dump(next_state, file)
    return 0


if __name__ == '__main__':
    sys.exit(main())
