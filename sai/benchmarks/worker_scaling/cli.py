import argparse

from .database import DEFAULT_DATABASE
from .fake_pipeline import DEFAULT_STAGE_SECONDS
from .seed import SCENARIOS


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

    run = subparsers.add_parser('run', help='시나리오를 Worker N개로 반복 측정')
    run.add_argument('--scenario', choices=SCENARIOS, default='W1')
    run.add_argument('--workers', type=_positive_int, default=1)
    run.add_argument('--repeat', type=_positive_int, default=3)
    run.add_argument('--companies', type=_positive_int, default=64)
    run.add_argument('--documents', type=_positive_int, default=3, help='회사별 미분류 원문 수')
    run.add_argument(
        '--stage-scale', type=_non_negative, default=1.0,
        help='단계 기준 지연 배수. 기본 지연: '
        + ', '.join(f'{stage}={seconds}s' for stage, seconds in DEFAULT_STAGE_SECONDS.items()),
    )
    run.add_argument('--jitter', type=_rate, default=0.2, help='단계 지연 ± 비율')
    run.add_argument('--error-rate', type=_rate, default=0.0, help='단계별 주입 오류 확률')
    run.add_argument('--seed', type=int, default=42)
    run.add_argument('--idle-seconds', type=_non_negative, default=0.2)
    run.add_argument('--stop-after-idle', type=_positive_int, default=5)
    run.add_argument('--timeout', type=float, default=1800, help='측정 1회 제한 시간(초)')
    run.add_argument('--database', default=DEFAULT_DATABASE)
    run.add_argument('--output-dir', help='기본값: benchmarks/results/worker_scaling')

    report = subparsers.add_parser('report', help='결과 JSON 여러 개를 Markdown 표로 출력')
    report.add_argument('results', nargs='+')

    # runner 가 하위 프로세스로 띄우는 내부 명령이다.
    worker = subparsers.add_parser('worker', help=argparse.SUPPRESS)
    worker.add_argument('--run-dir', required=True)
    worker.add_argument('--worker-id', type=int, required=True)

    return parser


def main(argv=None):
    options = build_parser().parse_args(argv)

    if options.command == 'worker':
        from .worker_proc import run_worker

        run_worker(options.run_dir, options.worker_id)
        return 0

    if options.command == 'report':
        from .report import load, markdown_table

        print(markdown_table(load(options.results)))
        return 0

    from .runner import DEFAULT_OUTPUT_DIR, run

    options.stage_seconds = {
        stage: seconds * options.stage_scale for stage, seconds in DEFAULT_STAGE_SECONDS.items()
    }
    options.output_dir = options.output_dir or DEFAULT_OUTPUT_DIR
    run(options)

    return 0
