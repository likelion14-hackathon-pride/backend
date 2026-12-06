import json
from pathlib import Path

from .metrics import scaling


SCALING_SCENARIOS = ('W1', 'W1-skew')

COLUMNS = (
    '시나리오', 'Worker', '유효/반복', 'makespan(s)', '처리량(Job/분)', '대기 평균(s)', '대기 p95(s)',
    '실행 평균(s)', '실행 p95(s)', '실패율', '동일 회사 겹침', '배율', '효율',
)

CONSISTENCY_COLUMNS = (
    '시나리오', 'Worker', '유효/반복', '요청', '생성 Job', '같은 대상 QUEUED 최대', 'QUEUED 중복 대상',
    '동일 회사 겹침(쌍)', '겹친 시간(s)', '원문 중복 처리', 'makespan(s)', '실패율',
)

FAULT_COLUMNS = (
    '시나리오', 'Worker', '유효/반복', 'reaper 정리', '정리 뒤 Worker 가 끝낸 Job', '상태 덮어쓰기',
    'fencing 차단', 'RUNNING 잔류(s)', '정리 기준 초과 지연(s)', 'makespan(s)',
)


def load(paths):
    return [json.loads(Path(path).read_text(encoding='utf-8')) for path in paths]


def _fmt(value, digits=2):
    if value is None:
        return '-'
    if isinstance(value, int):
        return str(value)

    return f'{value:.{digits}f}'


def _percent(value):
    return '-' if value is None else f'{value * 100:.1f}%'


def _header(columns):
    return [
        '| ' + ' | '.join(columns) + ' |',
        '|' + '|'.join([' --- '] * len(columns)) + '|',
    ]


def _row(values):
    return '| ' + ' | '.join(values) + ' |'


def _runs(item):
    return f'{item["valid_runs"]}/{item["repeat"]}'


def _sorted(results):
    return sorted(results, key=lambda item: (item['scenario'], item['workers']))


# 결과 파일 여러 개를 시나리오 묶음별 표로. W1 계열은 확장성, W2 는 정합성, W3 는 장애 지표를 보여 준다.
def markdown_table(results):
    tables = []
    scaling_results = [item for item in results if item['scenario'] in SCALING_SCENARIOS]
    if scaling_results:
        tables.append(scaling_table(scaling_results))
    consistency_results = [item for item in results if item['scenario'] == 'W2']
    if consistency_results:
        tables.append(consistency_table(consistency_results))
    fault_results = [item for item in results if item['scenario'].startswith('W3')]
    if fault_results:
        tables.append(fault_table(fault_results))

    return '\n\n'.join(tables)


# 배율·효율은 같은 시나리오의 Worker 1개 결과가 함께 주어졌을 때만 계산한다.
def scaling_table(results):
    results = _sorted(results)
    base = {
        item['scenario']: item['summary']['jobs.makespan_seconds']
        for item in results if item['workers'] == 1
    }

    lines = _header(COLUMNS)
    for item in results:
        summary = item['summary']
        speedup, efficiency = scaling(
            base.get(item['scenario']), summary['jobs.makespan_seconds'], item['workers']
        )
        lines.append(_row([
            item['scenario'],
            str(item['workers']),
            _runs(item),
            _fmt(summary['jobs.makespan_seconds']),
            _fmt(summary['jobs.throughput_per_minute'], 1),
            _fmt(summary['jobs.wait.mean']),
            _fmt(summary['jobs.wait.p95']),
            _fmt(summary['jobs.run.mean']),
            _fmt(summary['jobs.run.p95']),
            _percent(summary['jobs.failure_rate']),
            _fmt(summary['jobs.same_company_overlap.pairs'], 0),
            _fmt(speedup),
            _percent(efficiency),
        ]))

    return '\n'.join(lines)


def consistency_table(results):
    lines = _header(CONSISTENCY_COLUMNS)
    for item in _sorted(results):
        summary = item['summary']
        lines.append(_row([
            item['scenario'],
            str(item['workers']),
            _runs(item),
            _fmt(summary.get('requests.total'), 0),
            _fmt(summary.get('jobs.total'), 0),
            _fmt(summary.get('jobs.queued_duplicates.max_queued'), 0),
            _fmt(summary.get('jobs.queued_duplicates.keys_with_extra'), 0),
            _fmt(summary.get('jobs.same_company_overlap.pairs'), 0),
            _fmt(summary.get('jobs.same_company_overlap.seconds')),
            _fmt(summary.get('processing.extra_processings'), 0),
            _fmt(summary.get('jobs.makespan_seconds')),
            _percent(summary.get('jobs.failure_rate')),
        ]))

    return '\n'.join(lines)


def fault_table(results):
    lines = _header(FAULT_COLUMNS)
    for item in _sorted(results):
        summary = item['summary']
        lines.append(_row([
            item['scenario'],
            str(item['workers']),
            _runs(item),
            _fmt(summary.get('faults.reaped'), 0),
            _fmt(summary.get('faults.finished_after_reap'), 0),
            _fmt(summary.get('faults.overwritten'), 0),
            _fmt(summary.get('faults.fenced'), 0),
            _fmt(summary.get('faults.stuck_seconds')),
            _fmt(summary.get('faults.reap_delay_seconds')),
            _fmt(summary.get('jobs.makespan_seconds')),
        ]))

    return '\n'.join(lines)
