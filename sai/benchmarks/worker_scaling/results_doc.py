"""결과 문서의 표와 그래프를 결과 JSON 에서 만든다 (계획서 10-10: 문서 표는 손으로 옮기지 않는다).

문서에서 `<!-- results:이름 -->` 과 `<!-- /results:이름 -->` 사이만 만든다. 해석은 사람이 쓴다.
수치는 저장된 summary 를 옮기지 않고 반복 실행(runs)마다 남은 지표에서 다시 계산한다.
유효한 실행만 쓰고, 중앙값과 함께 최솟값·최댓값을 보인다.

manifest (JSON)
    {"before": "개선 전 커밋", "after": "개선 후 커밋", "results": ["결과 파일", ...], "explain": "explain 결과 파일"}
"""
import json
import math
import re
import statistics
from pathlib import Path

from .explain import markdown_table as explain_table
from .metrics import dig


DEFAULT_RESULTS_DIR = Path(__file__).resolve().parents[1] / 'results' / 'worker_scaling'
# README 요약 표의 실행 계획 행: (설명, 개선 전 쿼리 이름, 개선 후 쿼리 이름 후보).
# 개선 후는 앞에 있는 이름부터 찾는다. claim 인덱스(S3)를 재지 않은 예전 explain 결과에서도 표를 만들 수 있다.
SUMMARY_PLANS = (
    (
        '큐가 바쁠 때 claim',
        '개선 전 claim (회사 배타 없음, 개선 전 스키마)',
        ('개선 후 claim + claim 인덱스 (S3)', '개선 후 claim (회사 배타 NOT EXISTS)'),
    ),
    (
        '큐가 빌 때 claim',
        '빈 큐: 개선 전 claim (개선 전 스키마)',
        ('빈 큐: 개선 후 claim + claim 인덱스 (S3)', '빈 큐: 개선 후 claim'),
    ),
    (
        'reaper 정리 대상 조회',
        '개선 전 reaper 후보 조회 (개선 전 스키마)',
        ('개선 후 reaper 후보 조회 (lease 만료)',),
    ),
)
BLOCK = re.compile(
    r'(<!-- results:(?P<name>[\w-]+) -->\n)(?P<body>.*?)(<!-- /results:(?P=name) -->)', re.DOTALL
)
MB = 1024 * 1024


class ManifestError(ValueError):
    pass


def load_manifest(path, results_dir=DEFAULT_RESULTS_DIR):
    path = Path(path)
    manifest = json.loads(path.read_text(encoding='utf-8'))
    results_dir = Path(results_dir)

    def read(name):
        return json.loads((results_dir / name).read_text(encoding='utf-8'))

    results = {}
    for name in manifest['results']:
        item = read(name)
        commit = item['environment']['commit']
        if commit not in (manifest['before'], manifest['after']):
            raise ManifestError(f'{name}: before·after 어느 커밋도 아닙니다 ({commit})')
        key = (commit, item['scenario'], item['workers'])
        if key in results:
            raise ManifestError(f'같은 커밋·시나리오·Worker 결과가 둘입니다: {key}')
        results[key] = item

    return {
        'before': manifest['before'],
        'after': manifest['after'],
        'results': results,
        'explain': read(manifest['explain']) if manifest.get('explain') else None,
    }


# 유효한 반복에서 path 값의 중앙값·최솟값·최댓값. 값이 없으면(예전 하니스에 없는 지표) None.
def stat(item, path):
    if item is None:
        return None
    values = [dig(run, path) for run in item['runs'] if run['valid']]
    values = [value for value in values if value is not None]
    if not values:
        return None

    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def median(item, path):
    value = stat(item, path)

    return None if value is None else value['median']


# 정리 기준이 없는 하한: 가장 긴 Job 하나, 전체 일을 Worker 수로 나눈 시간 중 큰 쪽. 반복마다 내고 중앙값을 쓴다.
def lower_bound(item):
    if item is None:
        return None
    bounds = []
    for run in item['runs']:
        if not run['valid']:
            continue
        runs = run['jobs']['run']
        if runs['count'] == 0:
            continue
        total = runs['mean'] * runs['count']
        bounds.append(max(runs['max'], total / item['workers']))

    return statistics.median(bounds) if bounds else None


def fmt(value, digits=2):
    if value is None:
        return '-'
    if isinstance(value, int) or (isinstance(value, float) and digits == 0):
        return f'{value:,.0f}'

    return f'{value:,.{digits}f}'


def fmt_range(value, digits=2):
    if value is None:
        return '-'
    text = fmt(value['median'], digits)
    if value['min'] == value['max']:
        return text

    return f'{text} ({fmt(value["min"], digits)}~{fmt(value["max"], digits)})'


def megabytes(value):
    return None if value is None else value / MB


def percent(value):
    return '-' if value is None else f'{value * 100:.1f}%'


def arrow(before, after):
    return f'{before} → {after}'


def table(header, rows):
    lines = ['| ' + ' | '.join(header) + ' |', '|' + '|'.join([' --- '] * len(header)) + '|']
    lines += ['| ' + ' | '.join(row) + ' |' for row in rows]

    return '\n'.join(lines)


def valid(item):
    return '-' if item is None else f'{item["valid_runs"]}/{item["repeat"]}'


class Report:
    def __init__(self, data):
        self.before = data['before']
        self.after = data['after']
        self.results = data['results']
        self.explain = data['explain']

    def get(self, commit, scenario, workers):
        return self.results.get((commit, scenario, workers))

    def pair(self, scenario, workers):
        return self.get(self.before, scenario, workers), self.get(self.after, scenario, workers)

    def workers(self, scenario):
        return sorted({workers for _, name, workers in self.results if name == scenario})

    def scaling(self, commit, scenario, workers):
        base = median(self.get(commit, scenario, 1), 'jobs.makespan_seconds')
        makespan = median(self.get(commit, scenario, workers), 'jobs.makespan_seconds')
        if not base or not makespan:
            return None, None
        speedup = base / makespan

        return speedup, speedup / workers

    def environment(self):
        rows = []
        envs = {}
        for commit in (self.before, self.after):
            items = [item for (key, *_), item in self.results.items() if key == commit]
            envs[commit] = dict(items[0]['environment']) if items else {}
            envs[commit]['_dirty'] = any(item['environment'].get('dirty') for item in items)
            envs[commit]['_origins'] = sorted(
                run['origin'][:16].replace('T', ' ') for item in items for run in item['runs']
            )
        labels = (
            ('커밋', lambda env: env.get('commit') or '-'),
            ('작업 트리 변경', lambda env: '있음' if env['_dirty'] else '없음'),
            ('측정 시각 (UTC)', lambda env: (
                f'{env["_origins"][0]} ~ {env["_origins"][-1]}' if env['_origins'] else '-'
            )),
            ('Python', lambda env: env.get('python') or '-'),
            ('Django', lambda env: env.get('django') or '-'),
            ('PostgreSQL', lambda env: env.get('postgres') or '-'),
            ('OS', lambda env: env.get('os') or '-'),
            ('논리 CPU 수', lambda env: str(env.get('cpu_count') or '-')),
        )
        for label, value in labels:
            rows.append([label, value(envs[self.before]), value(envs[self.after])])

        return table(['항목', '개선 전', '개선 후'], rows)

    def w1(self, scenario='W1'):
        rows = []
        for workers in self.workers(scenario):
            before, after = self.pair(scenario, workers)
            speedup_before, efficiency_before = self.scaling(self.before, scenario, workers)
            speedup_after, efficiency_after = self.scaling(self.after, scenario, workers)
            bound = lower_bound(after)
            makespan = median(after, 'jobs.makespan_seconds')
            rows.append([
                str(workers),
                arrow(valid(before), valid(after)),
                fmt_range(stat(before, 'jobs.makespan_seconds')),
                fmt_range(stat(after, 'jobs.makespan_seconds')),
                arrow(fmt(median(before, 'jobs.throughput_per_minute'), 1),
                      fmt(median(after, 'jobs.throughput_per_minute'), 1)),
                arrow(fmt(speedup_before), fmt(speedup_after)),
                arrow(percent(efficiency_before), percent(efficiency_after)),
                arrow(fmt(median(before, 'jobs.wait.p95')), fmt(median(after, 'jobs.wait.p95'))),
                fmt(bound),
                fmt(makespan / bound if makespan and bound else None, 3),
                arrow(fmt(median(before, 'jobs.same_company_overlap.pairs'), 0),
                      fmt(median(after, 'jobs.same_company_overlap.pairs'), 0)),
            ])

        return table([
            'Worker', '유효/반복', '개선 전 makespan(s)', '개선 후 makespan(s)', '처리량(Job/분)',
            '배율', '효율', '대기 p95(s)', '개선 후 이론 하한(s)', '개선 후 하한 대비', '동일 회사 겹침',
        ], rows)

    def w1_chart(self):
        workers = self.workers('W1')
        after = [median(self.get(self.after, 'W1', count), 'jobs.throughput_per_minute') for count in workers]
        if not workers or None in after:
            return '(개선 후 W1 결과 없음)'
        linear = [after[0] * count for count in workers]
        top = math.ceil(max(after + linear) * 1.1 / 10) * 10

        return '\n'.join([
            '```mermaid',
            'xychart-beta',
            '    title "W1 처리량 (개선 후, Job/분)"',
            f'    x-axis "Worker 수" [{", ".join(str(count) for count in workers)}]',
            f'    y-axis "Job/분" 0 --> {top}',
            f'    bar [{", ".join(f"{value:.1f}" for value in after)}]',
            f'    line [{", ".join(f"{value:.1f}" for value in linear)}]',
            '```',
            '',
            '막대: 측정한 처리량, 선: Worker 1개 처리량 × Worker 수 (선형 확장)',
        ])

    def w2(self):
        before, after = self.pair('W2', 4)
        rows = [
            ('유효/반복', valid(before), valid(after)),
            ('요청 수', fmt(median(before, 'requests.total'), 0), fmt(median(after, 'requests.total'), 0)),
            ('생성된 Job', fmt_range(stat(before, 'jobs.total'), 0), fmt_range(stat(after, 'jobs.total'), 0)),
        ]
        for label, path, digits in (
            ('같은 대상 QUEUED 동시 최대', 'jobs.queued_duplicates.max_queued', 0),
            ('QUEUED 가 2개 이상이던 대상', 'jobs.queued_duplicates.keys_with_extra', 0),
            ('같은 회사 Job 겹침(쌍)', 'jobs.same_company_overlap.pairs', 0),
            ('같은 회사 Job 겹친 시간(s)', 'jobs.same_company_overlap.seconds', 2),
            ('원문 중복 분류(회)', 'processing.extra_processings', 0),
            ('DB rollback', 'database.rollbacks', 0),
            ('claim 재시도', 'workers.claim_retries.total', 0),
            ('makespan(s)', 'jobs.makespan_seconds', 2),
            ('실패율', 'jobs.failure_rate', None),
        ):
            if digits is None:
                rows.append((label, percent(median(before, path)), percent(median(after, path))))
            else:
                rows.append((label, fmt_range(stat(before, path), digits), fmt_range(stat(after, path), digits)))

        return table(['지표 (Worker 4개)', '개선 전', '개선 후'], [list(row) for row in rows])

    def w3(self):
        rows = []
        for scenario in ('W3-long', 'W3-kill', 'W3-pause'):
            before, after = self.pair(scenario, 2)
            if before is None and after is None:
                continue
            rows.append([
                scenario,
                arrow(valid(before), valid(after)),
                *[
                    arrow(fmt(median(before, path), digits), fmt(median(after, path), digits))
                    for path, digits in (
                        ('faults.reaped', 0),
                        ('faults.finished_after_reap', 0),
                        ('faults.overwritten', 0),
                        ('faults.fenced', 0),
                        ('faults.stuck_seconds', 2),
                        ('faults.reap_delay_seconds', 2),
                        ('jobs.makespan_seconds', 2),
                    )
                ],
            ])

        return table([
            '시나리오', '유효/반복', 'reaper 정리', '정리 뒤 Worker 가 끝낸 Job', '상태 덮어쓰기', 'fencing 차단',
            '회사가 멈춘 시간(s)', '정리 기준 초과 지연(s)', 'makespan(s)',
        ], rows)

    def resources(self):
        rows = []
        for scenario, workers in sorted({(name, count) for _, name, count in self.results}):
            before, after = self.pair(scenario, workers)

            def both(path, digits=2, convert=None):
                values = [median(item, path) for item in (before, after)]
                if convert is not None:
                    values = [convert(value) for value in values]

                return arrow(fmt(values[0], digits), fmt(values[1], digits))

            rows.append([
                scenario, str(workers),
                both('workers.cpu_seconds_total'),
                both('workers.peak_memory_bytes_max', 0, megabytes),
                both('database.commits', 0),
                both('database.rollbacks', 0),
                both('database.lock_wait.samples_with_wait', 0),
                both('database.deadlocks', 0),
                fmt(median(after, 'database.container.cpu_percent_mean'), 1),
                fmt(median(after, 'database.container.cpu_percent_max'), 1),
                fmt(megabytes(median(after, 'database.container.memory_bytes_max')), 0),
                fmt(median(after, 'workers.claim_retries.total'), 0),
            ])

        return table([
            '시나리오', 'Worker', 'Worker CPU 합(s)', 'Worker 최대 RSS(MB)', 'DB 커밋', 'DB rollback',
            'Lock 대기 샘플', 'deadlock', 'PostgreSQL CPU 평균(%)', 'PostgreSQL CPU 최대(%)',
            'PostgreSQL 메모리 최대(MB)', 'claim 재시도',
        ], rows)

    def explain_block(self):
        if self.explain is None:
            return '(explain 결과 없음)'
        config = self.explain['config']
        header = (
            f'커밋 `{self.explain["environment"]["commit"]}`, 회사 {config["companies"]}곳, '
            f'대기 Job {config["queued"]}개 (그중 {config["running"]}곳은 같은 회사 Job 실행 중), '
            f'EXPLAIN ANALYZE {config["repeat"]}회 중앙값'
        )

        return header + '\n\n' + explain_table(self.explain)

    # 가장 큰 이력 규모에서 쿼리 이름으로 실행 시간을 찾는다. 없으면 None.
    def plan_ms(self, labels):
        if self.explain is None:
            return None, None
        largest = max(self.explain['results'], key=lambda result: result['history'])
        queries = {query['label']: query for query in largest['queries']}
        for label in labels:
            if label in queries:
                return largest['history'], queries[label]['execution_ms']

        return largest['history'], None

    # README 용 요약. 시나리오별 표의 핵심 지표만 개선 전과 후로 나란히 보인다.
    def summary(self):
        def scaled(commit, workers):
            speedup, efficiency = self.scaling(commit, 'W1', workers)
            return '-' if speedup is None else f'{speedup:.2f}배 ({percent(efficiency)})'

        def both(scenario, workers, path, digits=0):
            before, after = self.pair(scenario, workers)
            return [fmt(median(before, path), digits), fmt(median(after, path), digits)]

        requests = median(self.get(self.after, 'W2', 4), 'requests.total')
        rows = [
            [f'W1 처리량 배율, Worker {workers}개 (효율)', scaled(self.before, workers), scaled(self.after, workers)]
            for workers in self.workers('W1') if workers > 1
        ]
        rows += [
            [f'W2 요청 {fmt(requests, 0)}건으로 생긴 Job', *both('W2', 4, 'jobs.total')],
            ['W2 같은 회사 Job 동시 실행(쌍)', *both('W2', 4, 'jobs.same_company_overlap.pairs')],
            ['W2 같은 원문 중복 분류(회)', *both('W2', 4, 'processing.extra_processings')],
            ['W3-long 살아 있는 Job 을 죽은 것으로 정리', *both('W3-long', 2, 'faults.finished_after_reap')],
            ['W3-kill 죽은 Worker 의 Job 이 RUNNING 으로 남은 시간(s)',
             *both('W3-kill', 2, 'faults.stuck_seconds', 2)],
            ['W3-pause 정리된 Job 을 깨어난 Worker 가 덮어씀', *both('W3-pause', 2, 'faults.overwritten')],
        ]
        for label, before_label, after_labels in SUMMARY_PLANS:
            history, before_ms = self.plan_ms((before_label,))
            _, after_ms = self.plan_ms(after_labels)
            if history is not None:
                rows.append([f'{label} (이력 {history:,}건, ms)', fmt(before_ms, 3), fmt(after_ms, 3)])

        repeats = '·'.join(str(count) for count in sorted({item['repeat'] for item in self.results.values()}))
        note = (
            f'W1~W3: 개선 전 `{self.before}`, 개선 후 `{self.after}`, Mock 지연, {repeats}회 반복 중 유효한 실행의 중앙값.'
        )
        if self.explain is not None:
            note += (
                f' 실행 계획: `{self.explain["environment"]["commit"]}` 에서 같은 데이터로 개선 전 스키마를 재현해 비교, '
                f'EXPLAIN ANALYZE {self.explain["config"]["repeat"]}회 중앙값.'
            )

        return table(['지표', '개선 전', '개선 후'], rows) + '\n\n' + note

    def blocks(self):
        return {
            'environment': self.environment,
            'w1': self.w1,
            'w1-chart': self.w1_chart,
            'w1-skew': lambda: self.w1('W1-skew'),
            'w2': self.w2,
            'w3': self.w3,
            'resources': self.resources,
            'explain': self.explain_block,
            'summary': self.summary,
        }


# 문서의 생성 블록을 다시 만든다. (새 문서, 달라진 블록 이름 목록, 문서에 없는 블록 이름 목록)
def render(document, report):
    blocks = report.blocks()
    changed = []
    seen = set()

    def replace(match):
        name = match['name']
        seen.add(name)
        if name not in blocks:
            raise ManifestError(f'알 수 없는 블록: {name}')
        body = blocks[name]().rstrip('\n') + '\n'
        if body != match['body']:
            changed.append(name)

        return match.group(1) + body + match.group(4)

    updated = BLOCK.sub(replace, document)

    return updated, changed, sorted(set(blocks) - seen)


def main(options):
    report = Report(load_manifest(options.manifest, options.results_dir or DEFAULT_RESULTS_DIR))
    path = Path(options.document)
    document = path.read_text(encoding='utf-8')
    updated, changed, missing = render(document, report)
    if missing:
        print(f'문서에 없는 블록: {", ".join(missing)}')
    if options.write:
        path.write_text(updated, encoding='utf-8')
        print(f'블록 {len(changed)}개를 다시 썼습니다: {", ".join(changed) or "없음"}')
        return 0
    if changed:
        print(f'결과 JSON 과 다른 블록: {", ".join(changed)}')
        return 1
    print('모든 블록이 결과 JSON 과 같습니다')

    return 0
