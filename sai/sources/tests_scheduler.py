import logging
import threading
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from companies.models import Company

from .models import Connection, IngestionJob, Item
from .worker import STALE_AFTER, schedule_forever, work_forever

Status = IngestionJob.Status


class SchedulerFixtureMixin:
    def setUp(self):
        self.company = Company.objects.create(name='에코랩', code='SCHD0001')
        self.connection = Connection.objects.create(
            company=self.company, kind=Connection.Kind.SLACK, bot_token='xoxb-test'
        )
        self.item = Item.objects.create(
            company=self.company, connection=self.connection, external_id='C001', label='#dev'
        )

    def job(self, **fields):
        return IngestionJob.objects.create(
            company=self.company, connection=self.connection, item_ids=[self.item.id], **fields
        )


def finish(job, *args):
    job.status = Status.SUCCEEDED
    job.save(update_fields=['status'])

    return job


class RunJobsCommandTests(SchedulerFixtureMixin, TestCase):
    def run_jobs(self, *args):
        call_command('run_jobs', '--interval', '0', '--stop-after-idle', '1', *args, stdout=StringIO())

    # 다중 Worker 구성. Job 처리만 하고 주기 작업은 run_scheduler 에 맡긴다.
    def test_no_schedule_only_runs_jobs(self):
        job = self.job()

        with (
            patch('sources.worker.run_ingestion', side_effect=finish),
            patch('sources.worker._run_schedule') as schedule,
        ):
            self.run_jobs('--no-schedule')

        schedule.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, Status.SUCCEEDED)

    # 옵션 없이 띄우던 기존 단일 Worker 배포는 그대로 큐가 빌 때 주기 작업을 돈다.
    def test_default_still_runs_the_schedule_when_idle(self):
        with patch('sources.worker._run_schedule', return_value=[]) as schedule:
            self.run_jobs()

        schedule.assert_called_once()

    def test_worker_id_is_added_to_every_log_line(self):
        factory = logging.getLogRecordFactory()

        def schedule(now):
            logging.getLogger('sources.worker').info('스케줄 확인 %s', 'ok')
            return []

        with (
            patch('sources.worker._run_schedule', side_effect=schedule),
            self.assertLogs('sources.worker', 'INFO') as logs,
        ):
            self.run_jobs('--worker-id', '3')

        self.assertIn('INFO:sources.worker:[worker 3] 스케줄 확인 ok', logs.output)
        # 명령이 끝나면 원래대로 돌아와 같은 프로세스의 다른 로그에 남지 않는다.
        self.assertIs(logging.getLogRecordFactory(), factory)

    def test_stop_after_idle_ends_the_loop(self):
        with (
            patch('sources.worker._run_schedule', return_value=[]),
            patch('sources.worker.time.sleep') as sleep,
        ):
            call_command(
                'run_jobs', '--interval', '5', '--stop-after-idle', '3', stdout=StringIO()
            )

        self.assertEqual(sleep.call_count, 2)


class SchedulerLoopTests(SchedulerFixtureMixin, TestCase):
    def test_work_forever_without_schedule_never_schedules(self):
        with patch('sources.worker._run_schedule') as schedule:
            work_forever(idle_seconds=0, stop_after_idle=3, schedule=False)

        schedule.assert_not_called()

    # 큐가 차 있어도 정리한다. Worker 루프 안에서는 큐가 빌 때만 돌아 멈춘 작업 정리가 무기한 밀렸다.
    # 스케줄러는 작업을 처리하지 않는다.
    def test_scheduler_reaps_while_jobs_are_waiting(self):
        stale = self.job(
            status=Status.RUNNING, started_at=timezone.now() - STALE_AFTER - timedelta(minutes=1)
        )
        other = Company.objects.create(name='그린랩', code='SCHD0002')
        waiting = IngestionJob.objects.create(company=other, item_ids=[])
        stop = threading.Event()

        def collect(now):
            stop.set()
            return 0

        with patch('sources.worker.collect_pending_answers', side_effect=collect):
            schedule_forever(every=timedelta(0), stop=stop)

        stale.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(stale.status, Status.FAILED)
        self.assertEqual(waiting.status, Status.QUEUED)

    # 한 바퀴가 실패해도 스케줄러는 끝나지 않는다. 끊긴 연결은 닫아 다음 바퀴에서 새로 연다.
    def test_failed_round_does_not_stop_the_scheduler(self):
        stop = threading.Event()
        rounds = []

        def round_(now):
            rounds.append(now)
            if len(rounds) == 1:
                raise RuntimeError('boom')
            stop.set()
            return []

        waits = []

        with (
            patch('sources.worker._run_schedule', side_effect=round_),
            patch('sources.worker.close_old_connections') as close,
            patch.object(stop, 'wait', side_effect=waits.append),
        ):
            schedule_forever(every=timedelta(0), stop=stop)

        self.assertEqual(len(rounds), 2)
        close.assert_called_once()
        # 주기 0 도 그대로 쓴다. 거짓 값이라고 기본값(60초)으로 바꾸면 안 된다.
        self.assertEqual(waits, [0.0, 0.0])

    def test_scheduler_waits_the_interval_between_rounds(self):
        stop = threading.Event()

        with (
            patch('sources.worker._run_schedule', return_value=[]),
            patch.object(stop, 'wait', side_effect=lambda seconds: stop.set()) as wait,
        ):
            schedule_forever(every=timedelta(seconds=60), stop=stop)

        wait.assert_called_once_with(60.0)


class RunSchedulerCommandTests(SchedulerFixtureMixin, TestCase):
    def test_once_runs_one_round(self):
        out = StringIO()
        job = self.job()

        with patch('sources.worker._run_schedule', return_value=[job]) as schedule:
            call_command('run_scheduler', '--once', stdout=out)

        schedule.assert_called_once()
        self.assertIn('주기 작업 1건을 큐에 넣었습니다', out.getvalue())

    def test_once_reports_a_skipped_round(self):
        out = StringIO()

        with patch('sources.management.commands.run_scheduler.run_schedule', return_value=None):
            call_command('run_scheduler', '--once', stdout=out)

        self.assertIn('다른 프로세스가 스케줄링 중이라 건너뛰었습니다', out.getvalue())
