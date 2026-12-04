import json
from pathlib import Path

from .metrics import scaling


COLUMNS = (
    '시나리오', 'Worker', '유효/반복', 'makespan(s)', '처리량(Job/분)', '대기 평균(s)', '대기 p95(s)',
    '실행 평균(s)', '실행 p95(s)', '실패율', '동일 회사 겹침', '배율', '효율',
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


# 결과 파일 여러 개를 표 하나로. 배율·효율은 같은 시나리오의 Worker 1개 결과가 함께 주어졌을 때만 계산한다.
def markdown_table(results):
    results = sorted(results, key=lambda item: (item['scenario'], item['workers']))
    base = {
        item['scenario']: item['summary']['jobs.makespan_seconds']
        for item in results if item['workers'] == 1
    }

    lines = [
        '| ' + ' | '.join(COLUMNS) + ' |',
        '|' + '|'.join([' --- '] * len(COLUMNS)) + '|',
    ]
    for item in results:
        summary = item['summary']
        speedup, efficiency = scaling(
            base.get(item['scenario']), summary['jobs.makespan_seconds'], item['workers']
        )
        row = [
            item['scenario'],
            str(item['workers']),
            f'{item["valid_runs"]}/{item["repeat"]}',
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
        ]
        lines.append('| ' + ' | '.join(row) + ' |')

    return '\n'.join(lines)
