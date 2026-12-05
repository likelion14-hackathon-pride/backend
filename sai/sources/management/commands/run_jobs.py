import faulthandler
import logging
import signal
from contextlib import contextmanager

from django.core.management.base import BaseCommand

from sources.worker import IDLE_SECONDS, drain, work_forever


# 이 프로세스가 남기는 모든 로그 앞에 Worker 이름을 붙인다. Worker 여러 개의 로그를 한곳에 모아 볼 때
# 어느 Worker 가 어느 작업을 잡았는지 가린다. 명령이 끝나면 원래대로 되돌린다.
@contextmanager
def _tag_logs(worker_id):
    if worker_id is None:
        yield
        return

    # 메시지는 나중에 msg % args 로 완성되므로 이름 안의 % 를 이스케이프한다.
    prefix = f'[worker {worker_id}] '.replace('%', '%%')
    make_record = logging.getLogRecordFactory()

    def tagged(*args, **kwargs):
        record = make_record(*args, **kwargs)
        record.msg = prefix + str(record.msg)
        return record

    logging.setLogRecordFactory(tagged)
    try:
        yield
    finally:
        logging.setLogRecordFactory(make_record)


class Command(BaseCommand):
    help = (
        '수집 작업 큐를 처리한다. 배포 환경에서는 systemd 서비스로 상시 실행한다. '
        'Worker 를 여러 개 띄울 때는 모두 --no-schedule 로 띄우고 run_scheduler 를 하나 띄운다.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='큐에 쌓인 것만 처리하고 종료한다. 로컬 확인이나 cron 용.',
        )
        parser.add_argument(
            '--interval',
            type=float,
            default=IDLE_SECONDS,
            help=f'큐가 비었을 때 다시 확인하기까지 대기 시간(초). 기본 {IDLE_SECONDS}',
        )
        parser.add_argument(
            '--no-schedule',
            action='store_true',
            help=(
                'Job 처리만 하고 주기 작업(멈춘 작업 정리, 답장 회수, 주기 수집)은 돌리지 않는다. '
                '주기 작업은 run_scheduler 가 맡는다.'
            ),
        )
        parser.add_argument(
            '--worker-id',
            help='로그 앞에 붙일 Worker 이름. systemd 템플릿 유닛에서는 인스턴스 이름(%%i)을 넘긴다.',
        )
        parser.add_argument(
            '--stop-after-idle',
            type=int,
            help='큐가 빈 채로 이만큼 연달아 쉬면 종료한다. 기본은 종료하지 않는다.',
        )

    def handle(self, *args, **options):
        with _tag_logs(options['worker_id']):
            self._run(options)

    def _run(self, options):
        name = f'Worker {options["worker_id"]}: ' if options['worker_id'] is not None else ''
        if options['once']:
            processed = drain()
            self.stdout.write(self.style.SUCCESS(f'{name}{processed}건 처리'))
            return

        # 워커가 CPU를 물고 놓지 않을 때 `kill -USR1 <pid>` 로 지금 어느 줄에서
        # 돌고 있는지 스택을 받는다. 로그가 없는 구간에서 추측 없이 지점을 짚는 유일한 방법이다.
        # SIGUSR1 은 윈도우에 없다. 로컬 개발에서는 조용히 넘어간다.
        if hasattr(signal, 'SIGUSR1'):
            faulthandler.register(signal.SIGUSR1)
            self.stdout.write('kill -USR1 로 스택을 덤프할 수 있습니다.')

        schedule = not options['no_schedule']
        self.stdout.write(
            f'{name}큐 대기 중 (간격 {options["interval"]}초, '
            f'주기 작업 {"포함" if schedule else "제외"}). Ctrl+C 로 종료.'
        )
        try:
            work_forever(
                idle_seconds=options['interval'],
                stop_after_idle=options['stop_after_idle'],
                schedule=schedule,
            )
        except KeyboardInterrupt:
            self.stdout.write('\n종료')
