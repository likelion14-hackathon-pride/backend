from django.core.management.base import BaseCommand
from django.utils import timezone

from sources.worker import SCHEDULE_EVERY, run_schedule, schedule_forever


class Command(BaseCommand):
    help = (
        '주기 작업(멈춘 작업 정리, 완료 Task 정리, 답장 회수, 주기 수집)을 큐 상태와 관계없이 '
        f'{int(SCHEDULE_EVERY.total_seconds())}초마다 돌린다. '
        'Worker 를 여러 개(run_jobs --no-schedule) 띄울 때 하나만 띄운다. '
        '실수로 여러 개 띄워도 한 바퀴는 한 프로세스만 돈다(PostgreSQL advisory lock).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='한 바퀴만 돌고 종료한다. 로컬 확인이나 cron 용.',
        )

    def handle(self, *args, **options):
        if options['once']:
            jobs = run_schedule(timezone.now())
            if jobs is None:
                self.stdout.write('다른 프로세스가 스케줄링 중이라 건너뛰었습니다')
            else:
                self.stdout.write(self.style.SUCCESS(f'주기 작업 {len(jobs)}건을 큐에 넣었습니다'))
            return

        self.stdout.write(
            f'스케줄러 시작 (주기 {int(SCHEDULE_EVERY.total_seconds())}초). Ctrl+C 로 종료.'
        )
        try:
            schedule_forever()
        except KeyboardInterrupt:
            self.stdout.write('\n종료')
