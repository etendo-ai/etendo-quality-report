#!/usr/bin/env python3
"""Daily Sonar coverage and Quality Coefficient (CQ) of Etendo Go, Schema Forge and Go's extra modules,
published to Datadog as metrics and as a dashboard."""
import argparse
import base64
import datetime
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

CORE_PROJECTS = [
    {'module': 'com.etendoerp.go', 'repo': 'etendo-ai/com.etendoerp.go', 'label': 'Etendo Go'},
    {'module': 'etendo_schema_forge', 'repo': 'etendo-ai/etendo_schema_forge', 'label': 'Schema Forge'},
    {'module': 'schema_forge_core', 'repo': 'etendo-ai/schema_forge_core', 'label': 'Schema Forge Core'},
]
ETENDO_CORE_PROJECTS = [
    {'module': 'etendo_core', 'repo': 'etendo-ai/etendo_core', 'label': 'Etendo Core'},
]
CORE_BRANCHES = ['main', 'develop']
REFERENCE_CORE_BRANCH = 'main'
GO_REPO = 'etendo-ai/com.etendoerp.go'
GO_REF = 'main'
EXTRA_MODULES_FILE = 'jenkinsExtraModules.txt'
EXTRA_BRANCHES_FILE = 'jenkinsExtraModulesBranches.txt'

CQ_METRICS = [
    'ncloc', 'blocker_violations', 'critical_violations', 'major_violations', 'minor_violations',
    'info_violations', 'security_hotspots', 'coverage', 'duplicated_lines_density', 'lines_to_cover',
]
NEW_CODE_METRICS = ['new_coverage', 'new_violations', 'new_lines_to_cover']
QUALITY_GATE = 'alert_status'
STALE_COMMIT_DAYS = 2
CI_ONLY_PREFIXES = ('.github/', '.githooks/')
CI_ONLY_SUFFIXES = ('.md',)
CI_ONLY_NAMES = ('Jenkinsfile', 'jenkinsExtraModules.txt', 'jenkinsExtraModulesBranches.txt')
CQ_DROP_POINTS = 5
COVERAGE_DROP_POINTS = 2
PREFIX = 'etendo.quality'
ALERTS_FAILED_METRIC = f'{PREFIX}.alerts_failed'
BASE_TAGS = ['product:etendo', 'source:sonar']
DASHBOARD_TITLE = 'Etendo — Calidad de código (Sonar)'
MANAGED_TAG = 'managed-by:etendo-quality-report'
GAUGE = 3


class HttpError(Exception):
    def __init__(self, status, url, body=''):
        super().__init__(f'HTTP {status} {url} {body[:200]}')
        self.status = status


def http(method, url, headers=None, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        request.add_header('Content-Type', 'application/json')
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode()
        except urllib.error.HTTPError as error:
            text = error.read().decode(errors='replace')
            if error.code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise HttpError(error.code, url, text) from None
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise


def parse_time(text):
    if not text:
        return None
    text = text.replace('Z', '+00:00')
    if len(text) > 5 and text[-5] in '+-' and text[-3] != ':':
        text = f'{text[:-2]}:{text[-2:]}'
    return datetime.datetime.fromisoformat(text)


class GitHub:
    def __init__(self, token):
        self.headers = {'Accept': 'application/vnd.github.raw', 'X-GitHub-Api-Version': '2022-11-28'}
        if token:
            self.headers['Authorization'] = f'Bearer {token}'

    def api(self, path):
        url = f'https://api.github.com/repos/{path}'
        try:
            return json.loads(http('GET', url, {**self.headers, 'Accept': 'application/vnd.github+json'}))
        except HttpError as error:
            if error.status in (404, 422):
                return None
            raise

    def last_commit(self, repo, branch=None):
        data = self.api(f'{repo}/commits/{urllib.parse.quote(branch, safe="") if branch else "HEAD"}')
        return parse_time(data['commit']['committer']['date']) if data else None

    def source_changes_since(self, repo, revision, branch=None):
        head = urllib.parse.quote(branch, safe='') if branch else 'HEAD'
        data = self.api(f'{repo}/compare/{revision}...{head}')
        if data is None:
            return None
        files = [f['filename'] for f in data.get('files', []) if not is_ci_only(f['filename'])]
        commits = data.get('commits', [])
        if not files or not commits:
            return {'files': files, 'lastCommit': None}
        return {'files': files, 'lastCommit': parse_time(commits[-1]['commit']['committer']['date'])}

    def file(self, repo, path, ref=None):
        url = f'https://api.github.com/repos/{repo}/contents/{urllib.parse.quote(path)}'
        if ref:
            url += f'?ref={urllib.parse.quote(ref, safe="")}'
        try:
            return http('GET', url, self.headers)
        except HttpError as error:
            if error.status == 404:
                return None
            raise


def is_ci_only(path):
    name = path.rsplit('/', 1)[-1]
    return path.startswith(CI_ONLY_PREFIXES) or path.endswith(CI_ONLY_SUFFIXES) or name in CI_ONLY_NAMES


class Sonar:
    def __init__(self, host, token):
        self.host = host.rstrip('/')
        self.headers = {'Authorization': 'Basic ' + base64.b64encode(f'{token}:'.encode()).decode()}

    def measures(self, key, branch):
        query = {'component': key, 'metricKeys': ','.join(CQ_METRICS + NEW_CODE_METRICS + [QUALITY_GATE])}
        if branch:
            query['branch'] = branch
        url = f'{self.host}/api/measures/component?{urllib.parse.urlencode(query)}'
        component = json.loads(http('GET', url, self.headers)).get('component', {})
        return parse_measures(component.get('measures', []))

    def last_analysis(self, key, branch):
        query = {'project': key, 'ps': 1}
        if branch:
            query['branch'] = branch
        url = f'{self.host}/api/project_analyses/search?{urllib.parse.urlencode(query)}'
        analyses = json.loads(http('GET', url, self.headers)).get('analyses', [])
        if not analyses:
            return None, None
        return parse_time(analyses[0].get('date')), analyses[0].get('revision')


def parse_measures(items):
    measures = {}
    for item in items:
        value = item.get('value', item.get('period', {}).get('value'))
        if value is None:
            continue
        if item['metric'] == QUALITY_GATE:
            measures['quality_gate_failed'] = 0.0 if value == 'OK' else 1.0
            measures[QUALITY_GATE] = value
        else:
            measures[item['metric']] = float(value)
    return measures


def parse_properties(text):
    values = {}
    for line in (text or '').splitlines():
        line = line.strip()
        if not line or line[0] in '#!' or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip()
    return values


def parse_extra_modules(modules_text, branches_text):
    branches = parse_properties(branches_text)
    modules = []
    for url in (modules_text or '').replace('\n', ',').split(','):
        url = url.strip()
        if not url:
            continue
        path = url.split(':', 1)[1] if url.startswith('git@') else urllib.parse.urlparse(url).path
        repo = path.strip('/').removesuffix('.git')
        name = repo.split('/')[-1]
        modules.append({'module': name, 'repo': repo, 'label': name, 'branch': branches.get(name)})
    return modules


def calc_module_cq(measures):
    kloc = max(1.0, measures.get('ncloc', 0) / 1000.0)
    blockers = measures.get('blocker_violations', 0)
    criticals = measures.get('critical_violations', 0)
    majors = measures.get('major_violations', 0)
    minors = measures.get('minor_violations', 0)
    infos = measures.get('info_violations', 0)
    pillars = {
        'criticals': 1.0 / (1.0 + blockers * 10 + criticals * 5),
        'security': 1.0 / (1.0 + measures.get('security_hotspots', 0) * 3),
        'coverage': measures.get('coverage', 0) / 100.0,
        'non_critical': 1.0 / (1.0 + (majors * 2 + minors + infos * 0.3) / kloc),
        'duplication': max(0.0, 1.0 - measures.get('duplicated_lines_density', 0) / 3.0),
    }
    cq = 100.0 * (0.30 * pillars['criticals'] + 0.30 * pillars['security'] + 0.20 * pillars['coverage']
                  + 0.15 * pillars['non_critical'] + 0.05 * pillars['duplication'])
    return cq, pillars


def calc_system_cq(modules):
    weighted = [m for m in modules if m['kloc'] > 0]
    total = sum(m['kloc'] for m in weighted)
    if not total:
        return None
    cq = 100.0
    for m in weighted:
        cq *= math.pow(max(0.01, m['cq']) / 100.0, m['kloc'] / total)
    return cq


def weighted_coverage(modules):
    lines = sum(m['measures'].get('lines_to_cover', 0) for m in modules)
    if not lines:
        return None
    covered = sum(m['measures'].get('lines_to_cover', 0) * m['measures'].get('coverage', 0) for m in modules)
    return covered / lines


def measure(project, branch, group, github, sonar, now=None):
    entry = {'module': project['module'], 'label': project['label'], 'repo': project['repo'],
             'group': group, 'branch': branch or 'default', 'analyzed': False}
    properties = github.file(project['repo'], 'sonar-project.properties', branch)
    if properties is None and branch:
        properties = github.file(project['repo'], 'sonar-project.properties')
    if properties is None:
        entry['reason'] = 'Sin sonar-project.properties'
        return entry
    key = parse_properties(properties).get('sonar.projectKey')
    if not key:
        entry['reason'] = 'sonar-project.properties sin sonar.projectKey'
        return entry
    entry['key'] = key
    try:
        measures = sonar.measures(key, branch)
    except HttpError as error:
        entry['reason'] = ('El proyecto o la rama no existe en Sonar' if error.status == 404
                           else f'Sonar respondió {error.status}')
        return entry
    if 'ncloc' not in measures:
        entry['reason'] = 'Sin análisis en Sonar'
        return entry
    cq, pillars = calc_module_cq(measures)
    entry.update({'analyzed': True, 'measures': measures, 'cq': cq, 'pillars': pillars,
                  'kloc': measures.get('ncloc', 0) / 1000.0})
    now = now or datetime.datetime.now(datetime.timezone.utc)
    analyzed_at, revision = sonar.last_analysis(key, branch)
    changes = github.source_changes_since(project['repo'], revision, branch) if revision else None
    if changes is not None:
        committed_at = changes['lastCommit']
        entry['unanalyzedFiles'] = len(changes['files'])
    else:
        committed_at = github.last_commit(project['repo'], branch)
    if analyzed_at:
        entry['analysisDate'] = analyzed_at.isoformat()
        entry['analysisAgeDays'] = max(0.0, (now - analyzed_at).total_seconds() / 86400)
    if revision:
        entry['analyzedRevision'] = revision
    if committed_at:
        entry['lastCommitDate'] = committed_at.isoformat()
    if analyzed_at:
        entry['unanalyzedCommitDays'] = (max(0.0, (committed_at - analyzed_at).total_seconds() / 86400)
                                         if committed_at else 0.0)
    if entry.get('unanalyzedCommitDays', 0) > STALE_COMMIT_DAYS:
        files = f' ({entry["unanalyzedFiles"]} archivos de código cambiados)' if 'unanalyzedFiles' in entry else ''
        entry['reason'] = (f'Código sin analizar: el análisis es {entry["unanalyzedCommitDays"]:.0f} días '
                           f'anterior al último commit{files}')
    elif 'coverage' not in measures:
        entry['reason'] = 'Analizado sin cobertura'
    return entry


def collect(github, sonar):
    modules_text = github.file(GO_REPO, EXTRA_MODULES_FILE, GO_REF)
    if modules_text is None:
        raise SystemExit(f'{GO_REPO}@{GO_REF}:{EXTRA_MODULES_FILE} not found')
    extras = parse_extra_modules(modules_text, github.file(GO_REPO, EXTRA_BRANCHES_FILE, GO_REF))
    entries = [measure(p, b, 'core', github, sonar) for p in CORE_PROJECTS for b in CORE_BRANCHES]
    entries += [measure(p, b, 'etendo_core', github, sonar) for p in ETENDO_CORE_PROJECTS for b in CORE_BRANCHES]
    entries += [measure(p, p['branch'], 'extra_module', github, sonar) for p in extras]
    analyzed = [e for e in entries if e['analyzed']]
    scopes = {
        'core': [e for e in analyzed if e['group'] == 'core' and e['branch'] == REFERENCE_CORE_BRANCH],
        'etendo_core': [e for e in analyzed
                        if e['group'] == 'etendo_core' and e['branch'] == REFERENCE_CORE_BRANCH],
        'extra_modules': [e for e in analyzed if e['group'] == 'extra_module'],
    }
    scopes['all'] = scopes['core'] + scopes['etendo_core'] + scopes['extra_modules']
    system = {name: {'cq': calc_system_cq(items), 'coverage': weighted_coverage(items),
                     'ncloc': sum(e['measures'].get('ncloc', 0) for e in items), 'modules': len(items)}
              for name, items in scopes.items()}
    return {'generatedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'sonar': sonar.host,
            'referenceCoreBranch': REFERENCE_CORE_BRANCH, 'system': system, 'modules': entries}


def to_series(report, timestamp):
    series = []

    def add(name, value, tags):
        if value is not None:
            series.append({'metric': f'{PREFIX}.{name}', 'type': GAUGE,
                           'points': [{'timestamp': timestamp, 'value': float(value)}],
                           'tags': BASE_TAGS + tags})

    for e in report['modules']:
        tags = [f'module:{e["module"]}', f'group:{e["group"]}', f'branch:{e["branch"]}']
        add('module.analyzed', 1 if e['analyzed'] else 0, tags)
        if not e['analyzed']:
            continue
        for metric in CQ_METRICS + NEW_CODE_METRICS + ['quality_gate_failed']:
            add(f'module.{metric}', e['measures'].get(metric), tags)
        add('module.analysis_age_days', e.get('analysisAgeDays'), tags)
        add('module.unanalyzed_commit_days', e.get('unanalyzedCommitDays'), tags)
        add('module.cq', e['cq'], tags)
        for pillar, value in e['pillars'].items():
            add(f'module.cq_{pillar}', value, tags)
    for scope, values in report['system'].items():
        tags = [f'scope:{scope}']
        add('system.cq', values['cq'], tags)
        add('system.coverage', values['coverage'], tags)
        add('system.ncloc', values['ncloc'], tags)
        add('system.modules', values['modules'], tags)
    add('unanalyzed_modules', sum(1 for e in report['modules'] if not e['analyzed']), [])
    add('quality_gate_failed_modules',
        sum(1 for e in report['modules'] if e['analyzed'] and e['measures'].get('quality_gate_failed')), [])
    add('stale_modules', sum(1 for e in report['modules'] if is_stale(e)), [])
    return series


def is_stale(entry):
    return entry.get('unanalyzedCommitDays', 0) > STALE_COMMIT_DAYS


def fmt(value, digits=1):
    return '—' if value is None else f'{value:.{digits}f}'


def unanalyzed_note(report):
    rows = [f'| {e["label"]} | {e["branch"]} | {e["reason"]} |' for e in report['modules'] if not e['analyzed']]
    partial = [f'| {e["label"]} | {e["branch"]} | {e["reason"]} |'
               for e in report['modules'] if e['analyzed'] and e.get('reason')]
    if not rows and not partial:
        return '**Todos los módulos tienen su último commit analizado en Sonar, con cobertura.**'
    return ('**Módulos sin medir, con commits sin analizar o sin cobertura**\n\n'
            '| Módulo | Rama | Motivo |\n|---|---|---|\n' + '\n'.join(rows + partial))


def dashboard(report):
    scope = 'product:etendo'
    note = (f'Fuente: {report["sonar"]}. Última medición: {report["generatedAt"]}. '
            f'Go, Schema Forge, Schema Forge Core y Etendo Core se suman al sistema con la rama {report["referenceCoreBranch"]}; '
            'los módulos extra, con la rama que Go fija en jenkinsExtraModulesBranches.txt. '
            'CQ = 30% críticos + 30% seguridad (hotspots) + 20% cobertura + 15% no críticos por kLOC + 5% duplicación; '
            'el del sistema es la media geométrica ponderada por kLOC. '
            f'«Commits sin analizar»: el último análisis de la rama es más de {STALE_COMMIT_DAYS} días anterior a su último commit. '
            '«Código nuevo»: el período de código nuevo que define Sonar para cada proyecto.')

    def place(definition, x, y, width, height):
        return {'definition': definition, 'layout': {'x': x, 'y': y, 'width': width, 'height': height}}

    def value(title, query, precision=1, unit=None):
        definition = {'type': 'query_value', 'title': title, 'precision': precision, 'autoscale': False,
                      'time': {'live_span': '1d'}, 'requests': [{'q': query, 'aggregator': 'last'}]}
        if unit:
            definition['custom_unit'] = unit
        return definition

    def table(title, columns, group=None, branch=None, order='asc'):
        tags = ','.join([scope] + ([f'group:{group}'] if group else []) + ([f'branch:{branch}'] if branch else []))

        def column(i, metric, alias):
            formula = {'formula': f'q{i}', 'alias': alias}
            if i == 0:
                formula['limit'] = {'count': 100, 'order': order}
            if metric == 'unanalyzed_commit_days':
                formula['conditional_formats'] = [
                    {'comparator': '>', 'value': STALE_COMMIT_DAYS, 'palette': 'white_on_red'}]
            return formula

        return {
            'type': 'query_table', 'title': title, 'time': {'live_span': '1d'},
            'requests': [{
                'response_format': 'scalar',
                'queries': [{'data_source': 'metrics', 'name': f'q{i}', 'aggregator': 'last',
                             'query': f'avg:{PREFIX}.module.{metric}{{{tags}}} by {{module,branch}}'}
                            for i, (metric, _) in enumerate(columns)],
                'formulas': [column(i, metric, alias) for i, (metric, alias) in enumerate(columns)],
            }]}

    def note_widget(content):
        return {'type': 'note', 'content': content, 'background_color': 'white', 'font_size': '14',
                'text_align': 'left', 'show_tick': False}

    def evolution(title, metric):
        return {'type': 'timeseries', 'title': title, 'time': {'live_span': '3mo'},
                'requests': [{'q': f'avg:{PREFIX}.system.{metric}{{{scope}}} by {{scope}}', 'display_type': 'line'}]}

    main_columns = [('cq', 'CQ'), ('coverage', 'Cobertura %'), ('blocker_violations', 'Blockers'),
                    ('critical_violations', 'Críticos'), ('security_hotspots', 'Hotspots'),
                    ('unanalyzed_commit_days', 'Días sin analizar')]
    detail_columns = [('new_violations', 'Problemas nuevos'), ('new_coverage', 'Cobertura código nuevo %'),
                      ('quality_gate_failed', 'Quality gate en rojo'),
                      ('duplicated_lines_density', 'Duplicación %'), ('ncloc', 'Líneas')]

    widgets = [
        place(note_widget(note), 0, 0, 6, 4),
        place(value('CQ del sistema (todo)', f'avg:{PREFIX}.system.cq{{{scope},scope:all}}'), 6, 0, 3, 2),
        place(value('Cobertura ponderada (todo)', f'avg:{PREFIX}.system.coverage{{{scope},scope:all}}', unit='%'),
              9, 0, 3, 2),
        place(value('CQ Go + Schema Forge', f'avg:{PREFIX}.system.cq{{{scope},scope:core}}'), 6, 2, 2, 2),
        place(value('CQ Etendo Core', f'avg:{PREFIX}.system.cq{{{scope},scope:etendo_core}}'), 8, 2, 2, 2),
        place(value('CQ módulos extra', f'avg:{PREFIX}.system.cq{{{scope},scope:extra_modules}}'), 10, 2, 2, 2),
        place(value('Quality gate en rojo', f'max:{PREFIX}.quality_gate_failed_modules{{{scope}}}', precision=0),
              0, 4, 4, 2),
        place(value('Con commits sin analizar', f'max:{PREFIX}.stale_modules{{{scope}}}', precision=0), 4, 4, 4, 2),
        place(value('Módulos sin medir', f'max:{PREFIX}.unanalyzed_modules{{{scope}}}', precision=0), 8, 4, 4, 2),
        place(evolution('CQ del sistema — evolución', 'cq'), 0, 6, 6, 3),
        place(evolution('Cobertura ponderada — evolución', 'coverage'), 6, 6, 6, 3),
        place(table('Go y Schema Forge — main', main_columns, 'core', 'main'), 0, 9, 12, 3),
        place(table('Go y Schema Forge — develop', main_columns, 'core', 'develop'), 0, 12, 12, 3),
        place(table('Etendo Core — main y develop', main_columns, 'etendo_core'), 0, 15, 12, 2),
        place(table('Módulos extra de Go', main_columns, 'extra_module'), 0, 17, 12, 7),
        place(table('Detalle por módulo y rama', detail_columns, order='desc'), 0, 24, 12, 7),
        place(note_widget(unanalyzed_note(report)), 0, 31, 12, 4),
    ]
    return {'title': DASHBOARD_TITLE, 'layout_type': 'ordered', 'reflow_type': 'fixed', 'widgets': widgets,
            'description': 'Cobertura y coeficiente de calidad desde sonar1; lo publica el workflow Quality report de etendo-ai/etendo-quality-report.'}


def monitors(notify=''):
    footer = f'\n\n{notify}'.rstrip() if notify else ''
    common = {'tags': ['product:etendo', 'source:sonar', MANAGED_TAG], 'priority': 3}
    module = f'{PREFIX}.module'

    def increase(name, metric, what, hint):
        return {**common, 'name': f'[Calidad] {name}', 'type': 'query alert',
                'query': f'change(max(last_1d),last_1d):max:{module}.{metric}{{product:etendo}} by {{module,branch}} > 0',
                'message': (f'{{{{module.name}}}} ({{{{branch.name}}}}) sumó {{{{value}}}} {what} respecto del día anterior. '
                            f'{hint}' + footer),
                'options': {'thresholds': {'critical': 0}, 'notify_no_data': False,
                            'require_full_window': False, 'renotify_interval': 0}}

    return [
        increase('Quality gate pasó a rojo', 'quality_gate_failed', 'quality gate en rojo (antes OK)',
                 'Ver en Sonar qué condición del quality gate falla.'),
        {**common, 'name': f'[Calidad] Cobertura de un módulo bajó más de {COVERAGE_DROP_POINTS} puntos',
         'type': 'query alert',
         'query': (f'change(avg(last_1d),last_1d):avg:{module}.coverage{{product:etendo}} by {{module,branch}} '
                   f'< -{COVERAGE_DROP_POINTS}'),
         'message': ('La cobertura de {{module.name}} ({{branch.name}}) bajó {{value}} puntos respecto del día anterior: '
                     'entró código sin tests o se dejaron de correr tests.' + footer),
         'options': {'thresholds': {'critical': -COVERAGE_DROP_POINTS}, 'notify_no_data': False,
                     'require_full_window': False, 'renotify_interval': 0}},
        {**common, 'name': '[Calidad] CQ de un módulo cayó más de 5 puntos', 'type': 'query alert',
         'query': f'change(avg(last_1d),last_1d):avg:{module}.cq{{product:etendo}} by {{module,branch}} < -{CQ_DROP_POINTS}',
         'message': ('El CQ de {{module.name}} ({{branch.name}}) bajó {{value}} puntos respecto del día anterior. '
                     'Revisar en Sonar qué entró: blockers/críticos, hotspots o cobertura.' + footer),
         'options': {'thresholds': {'critical': -CQ_DROP_POINTS}, 'notify_no_data': False,
                     'require_full_window': False, 'renotify_interval': 0}},
        {**common, 'name': '[Calidad] Commits sin analizar en Sonar', 'type': 'query alert',
         'query': f'max(last_1d):max:{module}.unanalyzed_commit_days{{product:etendo}} by {{module,branch}} > {STALE_COMMIT_DAYS}',
         'message': ('El último análisis en Sonar de {{module.name}} ({{branch.name}}) es {{value}} días anterior a su '
                     'último commit: el pipeline no está analizando o sube a otro Sonar.' + footer),
         'options': {'thresholds': {'critical': STALE_COMMIT_DAYS}, 'notify_no_data': False,
                     'require_full_window': False, 'renotify_interval': 0}},
        {**common, 'name': '[Calidad] El reporte de calidad dejó de publicar', 'type': 'query alert',
         'query': f'max(last_1d):max:{PREFIX}.system.modules{{product:etendo,scope:all}} < 1',
         'message': ('El workflow Quality report (etendo-ai/etendo-quality-report) no publicó métricas en las últimas 48 h o no midió ningún '
                     'módulo: el dashboard de calidad está desactualizado.' + footer),
         'options': {'thresholds': {'critical': 1}, 'notify_no_data': True, 'no_data_timeframe': 2880,
                     'require_full_window': False, 'renotify_interval': 0}},
        {**common, 'name': '[Calidad] No se pudieron enviar los avisos de issues nuevos', 'type': 'query alert',
         'query': f'max(last_1d):max:{ALERTS_FAILED_METRIC}{{product:etendo}} > 0',
         'message': ('Falló el paso de avisos del workflow Quality report (etendo-ai/etendo-quality-report): puede haber '
                     'issues nuevos en Sonar sin avisar. Ver el log de la última corrida en GitHub Actions.' + footer),
         'options': {'thresholds': {'critical': 0}, 'notify_no_data': False,
                     'require_full_window': False, 'renotify_interval': 0}},
    ]


class Datadog:
    def __init__(self, site, api_key, app_key=None):
        self.base = f'https://api.{site}'
        self.headers = {'DD-API-KEY': api_key}
        if app_key:
            self.headers['DD-APPLICATION-KEY'] = app_key

    def send(self, series):
        for start in range(0, len(series), 500):
            http('POST', f'{self.base}/api/v2/series', self.headers, {'series': series[start:start + 500]})

    def upsert_dashboard(self, definition):
        found = json.loads(http('GET', f'{self.base}/api/v1/dashboard', self.headers)).get('dashboards', [])
        matches = [d for d in found if d['title'] == definition['title']]
        if len(matches) > 1:
            raise SystemExit(f'{len(matches)} dashboards titled "{definition["title"]}"; leave only one')
        if matches:
            saved = http('PUT', f'{self.base}/api/v1/dashboard/{matches[0]["id"]}', self.headers, definition)
        else:
            saved = http('POST', f'{self.base}/api/v1/dashboard', self.headers, definition)
        return json.loads(saved)

    def upsert_monitors(self, definitions):
        query = urllib.parse.urlencode({'monitor_tags': MANAGED_TAG})
        existing = json.loads(http('GET', f'{self.base}/api/v1/monitor?{query}', self.headers))
        by_name = {}
        for monitor in existing:
            by_name.setdefault(monitor['name'], []).append(monitor)
        saved = []
        for definition in definitions:
            matches = by_name.get(definition['name'], [])
            if len(matches) > 1:
                raise SystemExit(f'{len(matches)} monitors named "{definition["name"]}"; leave only one')
            if matches:
                result = http('PUT', f'{self.base}/api/v1/monitor/{matches[0]["id"]}', self.headers, definition)
            else:
                result = http('POST', f'{self.base}/api/v1/monitor', self.headers, definition)
            saved.append(json.loads(result))
        return saved


def summary(report):
    lines = [f'{"Módulo":<58} {"Rama":<8} {"CQ":>6} {"Cob%":>6} {"Nuevo%":>7} {"QG":>5} {"kLOC":>7} {"Atraso":>7}  Nota']
    for e in report['modules']:
        m = e.get('measures', {})
        lines.append(f'{e["label"]:<58} {e["branch"]:<8} {fmt(e.get("cq"), 1):>6} {fmt(m.get("coverage"), 1):>6} '
                     f'{fmt(m.get("new_coverage"), 1):>7} {m.get(QUALITY_GATE, "—"):>5} {fmt(e.get("kloc"), 1):>7} '
                     f'{fmt(e.get("unanalyzedCommitDays"), 0):>7}  {e.get("reason", "")}')
    for name, values in report['system'].items():
        lines.append(f'Sistema {name}: CQ {fmt(values["cq"], 2)} · cobertura {fmt(values["coverage"], 1)}% '
                     f'· {values["modules"]} módulos')
    return '\n'.join(lines)


def counts(report):
    modules = report['modules']
    analyzed = sum(1 for e in modules if e['analyzed'])
    stale = sum(1 for e in modules if is_stale(e))
    failed = sum(1 for e in modules if e['analyzed'] and e['measures'].get('quality_gate_failed'))
    return (f'{len(modules)} módulos/ramas: {analyzed} medidos, {len(modules) - analyzed} sin medir, '
            f'{stale} con código sin analizar, {failed} con el quality gate en rojo')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default='report.json', help='Where to write the collected report')
    parser.add_argument('--dry-run', action='store_true', help='Collect and print, do not send to Datadog')
    parser.add_argument('--dashboard', action='store_true', help='Also create or update the Datadog dashboard')
    parser.add_argument('--monitors', action='store_true', help='Also create or update the Datadog monitors')
    parser.add_argument('--verbose', action='store_true', help='Print the figures of every module (keep it out of public logs)')
    args = parser.parse_args(argv)

    env = os.environ
    missing = [k for k in ('SONAR_HOST_URL', 'SONAR_TOKEN', 'GITHUB_TOKEN') if not env.get(k)]
    if not args.dry_run:
        missing += [k for k in ('DD_API_KEY',) if not env.get(k)]
        if (args.dashboard or args.monitors) and not env.get('DD_APP_KEY'):
            missing.append('DD_APP_KEY')
    if missing:
        raise SystemExit(f'Missing environment variables: {", ".join(missing)}')

    report = collect(GitHub(env['GITHUB_TOKEN']), Sonar(env['SONAR_HOST_URL'], env['SONAR_TOKEN']))
    with open(args.out, 'w') as file:
        json.dump(report, file, indent=2, ensure_ascii=False)
    print(summary(report) if args.verbose else counts(report))

    series = to_series(report, int(time.time()))
    if args.dry_run:
        print(f'Dry run: {len(series)} series not sent')
        return 0
    datadog = Datadog(env.get('DD_SITE', 'datadoghq.eu'), env['DD_API_KEY'], env.get('DD_APP_KEY'))
    datadog.send(series)
    print(f'Sent {len(series)} series to Datadog')
    if args.dashboard:
        saved = datadog.upsert_dashboard(dashboard(report))
        print(f'Dashboard: https://app.{env.get("DD_SITE", "datadoghq.eu")}{saved.get("url", "")}')
    if args.monitors:
        for monitor in datadog.upsert_monitors(monitors(env.get('DD_NOTIFY', ''))):
            print(f'Monitor {monitor["id"]}: {monitor["name"]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
