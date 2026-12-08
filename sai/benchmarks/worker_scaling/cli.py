import argparse

from .database import DEFAULT_DATABASE
from .explain import DEFAULT_HISTORY
from .fake_pipeline import DEFAULT_COLLECT_SECONDS, DEFAULT_STAGE_SECONDS
from .seed import DEFAULT_COMPANIES, SCENARIOS


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('1 이상이어야 합니다')

    return number


def _non_negative(value):
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError('0 이상이어야 합니다')

    return number


def _positive(value):
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('0보다 커야 합니다')

    return number


def _rate(value):
    number = float(value)
    if not 0 <= number <= 1:
        raise argparse.ArgumentTypeError('0과 1 사이여야 합니다')

    return number


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m benchmarks.worker_scaling',
        description=(
            '수집 작업 큐와 Worker 구조의 처리량·대기 시간을 같은 조건에서 다시 잰다. '
            'AI 단계만 지연을 통제한 가짜로 바꾸고 claim·run_job·상태 저장은 실제 코드를 실행한다. '
            '이름이 _bench 로 끝나는 DB에서만 실행되며 실행마다 그 DB의 데이터를 모두 지운다.'
        ),
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    run = subparsers.add_parser(
        'run', help='시나리오를 Worker N개로 반복 측정',
        description=(
            'W1: 회사마다 PROCESS Job 1개 (확장성). W1-skew: 첫 Job 만 8배 길게 (공정성). '
            'W2: 회사마다 수집 API·GitHub 웹훅 요청을 동시에 보낸 뒤 주기적으로 더 보낸다 (생성·실행 정합성). '
            'W3-long: STALE 의 약 3배 걸리는 Job. W3-kill: 실행 중 Worker 강제 종료. '
            'W3-pause: 실행 중 Worker 일시 정지 (장애). W3 는 별도 스케줄러 프로세스에서 reaper 를 켜고 '
            'STALE(lease)·heartbeat·스케줄 주기를 줄인다. Worker 는 run_jobs --no-schedule 을 돈다.'
        ),
    )
    run.add_argument('--scenario', choices=SCENARIOS, default='W1')
    run.add_argument('--workers', type=_positive_int, default=1)
    run.add_argument('--repeat', type=_positive_int, default=3)
    run.add_argument(
        '--companies', type=_positive_int,
        help='기본값: ' + ', '.join(f'{name}={count}' for name, count in DEFAULT_COMPANIES.items()),
    )
    run.add_argument(
        '--documents', type=_positive_int, default=3,
        help='회사별 미분류 원문 수 (W2 는 채널·레포마다)',
    )
    run.add_argument(
        '--stage-scale', type=_non_negative, default=1.0,
        help='단계 기준 지연 배수. 기본 지연: '
        + ', '.join(f'{stage}={seconds}s' for stage, seconds in DEFAULT_STAGE_SECONDS.items()),
    )
    run.add_argument(
        '--collect-seconds', type=_non_negative, default=DEFAULT_COLLECT_SECONDS,
        help='COLLECT Job 의 수집 단계 기준 지연 (W2)',
    )
    run.add_argument('--jitter', type=_rate, default=0.2, help='단계 지연 ± 비율')
    run.add_argument('--error-rate', type=_rate, default=0.0, help='단계별 주입 오류 확률')
    run.add_argument('--seed', type=int, default=42)
    run.add_argument('--idle-seconds', type=_non_negative, default=0.2)
    run.add_argument('--stop-after-idle', type=_positive_int, default=5)
    run.add_argument('--timeout', type=float, default=1800, help='측정 1회 제한 시간(초)')

    w2 = run.add_argument_group('W2 요청 부하')
    w2.add_argument('--burst', type=_positive_int, default=100, help='측정 시작 때 회사마다 보내는 요청 수')
    w2.add_argument('--clients', type=_positive_int, default=16, help='동시에 요청을 보내는 스레드 수')
    w2.add_argument('--interval', type=_positive, default=3.0, help='주기 요청 간격(초)')
    w2.add_argument('--rounds', type=int, default=5, help='주기 요청 횟수')

    w3 = run.add_argument_group('W3 장애')
    w3.add_argument(
        '--stale-seconds', type=_positive, default=10.0,
        help=(
            'reaper 가 RUNNING Job 을 죽은 것으로 보는 시간. lease 가 없는 Job 은 시작 후 이 시간(STALE_AFTER, '
            '실제 기본값 30분), lease 가 있는 Job 은 마지막 연장 후 이 시간(JOB_LEASE_SECONDS, 실제 기본값 120초)'
        ),
    )
    w3.add_argument(
        '--heartbeat-seconds', type=_positive, default=2.0,
        help='Worker 가 lease 를 연장하는 주기 (JOB_HEARTBEAT_SECONDS). 실제 기본값은 30초',
    )
    w3.add_argument(
        '--schedule-seconds', type=_positive, default=2.0,
        help='별도 스케줄러 프로세스가 reaper 를 도는 주기. 실제 기본값은 60초',
    )
    w3.add_argument('--fault-after', type=_non_negative, default=1.0, help='대상 Job 시작 후 장애까지(초)')
    w3.add_argument('--pause-seconds', type=_positive, help='W3-pause 정지 시간. 기본값: STALE 의 2배')
    run.add_argument('--database', default=DEFAULT_DATABASE)
    run.add_argument(
        '--db-container',
        help='PostgreSQL 컨테이너 이름. 주면 측정하는 동안 docker stats 로 CPU·메모리를 샘플링한다',
    )
    run.add_argument('--output-dir', help='기본값: benchmarks/results/worker_scaling')

    report = subparsers.add_parser('report', help='결과 JSON 여러 개를 Markdown 표로 출력')
    report.add_argument('results', nargs='+')

    explain = subparsers.add_parser(
        'explain', help='Job 이력을 넣고 claim·reaper·enqueue·heartbeat 쿼리의 실행 계획을 비교',
        description=(
            '실제 코드가 보내는 SQL 을 잡아 EXPLAIN (ANALYZE, BUFFERS) 로 반복 실행한다. '
            '개선 전 claim·reaper 와 부분 유니크 인덱스가 없는 스키마도 같은 데이터에서 잰다 (트랜잭션 안에서 지우고 롤백).'
        ),
    )
    explain.add_argument(
        '--history', type=_positive_int, nargs='+', default=list(DEFAULT_HISTORY),
        help='끝난 Job 이력 건수. 여러 개를 주면 차례로 잰다',
    )
    explain.add_argument('--companies', type=_positive_int, default=200)
    explain.add_argument('--queued', type=_positive_int, default=64, help='대기 Job 수 (회사마다 1개)')
    explain.add_argument(
        '--running', type=_positive_int, default=8,
        help='실행 중 Job 수. 이 회사들의 대기 Job 은 회사 배타로 claim 되지 않는다',
    )
    explain.add_argument('--expired', type=_positive_int, default=2, help='실행 중 Job 가운데 lease 가 만료된 수')
    explain.add_argument('--repeat', type=_positive_int, default=7, help='쿼리마다 EXPLAIN ANALYZE 반복 횟수')
    explain.add_argument('--seed', type=int, default=42)
    explain.add_argument('--database', default=DEFAULT_DATABASE)
    explain.add_argument('--output-dir', help='기본값: benchmarks/results/worker_scaling')

    doc = subparsers.add_parser(
        'doc', help='결과 JSON 으로 결과 문서의 표·그래프를 채우거나(--write) 문서 수치가 맞는지 검사',
        description=(
            '문서의 <!-- results:이름 --> 와 <!-- /results:이름 --> 사이를 결과 JSON 에서 다시 계산한 값으로 만든다. '
            '--write 가 없으면 바꾸지 않고 다른 블록만 알려 주며, 하나라도 다르면 1 로 끝난다.'
        ),
    )
    doc.add_argument('manifest', help='비교할 결과 파일 목록 JSON (before, after, results, explain)')
    doc.add_argument('document', help='결과 문서 Markdown')
    doc.add_argument('--write', action='store_true')
    doc.add_argument('--results-dir', help='결과 파일 위치. 기본값: benchmarks/results/worker_scaling')

    # runner 가 하위 프로세스로 띄우는 내부 명령이다.
    worker = subparsers.add_parser('worker', help=argparse.SUPPRESS)
    worker.add_argument('--run-dir', required=True)
    worker.add_argument('--worker-id', type=int, required=True)
    scheduler = subparsers.add_parser('scheduler', help=argparse.SUPPRESS)
    scheduler.add_argument('--run-dir', required=True)

    return parser


def main(argv=None):
    parser = build_parser()
    options = parser.parse_args(argv)

    if options.command == 'worker':
        from .worker_proc import run_worker

        run_worker(options.run_dir, options.worker_id)
        return 0

    if options.command == 'scheduler':
        from .worker_proc import run_scheduler

        run_scheduler(options.run_dir)
        return 0

    if options.command == 'report':
        from .report import load, markdown_table

        print(markdown_table(load(options.results)))
        return 0

    if options.command == 'explain':
        from .explain import run as run_explain

        if not 0 < options.expired < options.running < options.queued <= options.companies:
            parser.error('0 < --expired < --running < --queued <= --companies 여야 합니다')
        run_explain(options)
        return 0

    if options.command == 'doc':
        from .results_doc import main as run_doc

        return run_doc(options)

    from .runner import DEFAULT_OUTPUT_DIR, run

    if options.heartbeat_seconds >= options.stale_seconds:
        parser.error('--heartbeat-seconds 는 --stale-seconds 보다 짧아야 합니다')
    options.stage_seconds = {
        stage: seconds * options.stage_scale for stage, seconds in DEFAULT_STAGE_SECONDS.items()
    }
    options.output_dir = options.output_dir or DEFAULT_OUTPUT_DIR
    run(options)

    return 0
