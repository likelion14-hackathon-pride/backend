import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Membership, User
from companies.models import Company

from . import worker
from .github_webhook import handle_github_event
from .models import Connection, IngestionJob, Item
from .queue import QUEUED_CONSTRAINT, EnqueueConflict, enqueue_job

Kind = IngestionJob.Kind
Status = IngestionJob.Status


class EnqueueJobTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='에코랩', code='QUEUE001')
        self.slack = Connection.objects.create(
            company=self.company, kind=Connection.Kind.SLACK, bot_token='xoxb-test'
        )
        self.dev, self.ops = [
            Item.objects.create(
                company=self.company, connection=self.slack, external_id=external_id, label=label
            )
            for external_id, label in (('C001', '#dev'), ('C002', '#ops'))
        ]
        self.github = Connection.objects.create(
            company=self.company, kind=Connection.Kind.GITHUB, external_workspace_id='42'
        )
        self.api, self.web = [
            Item.objects.create(
                company=self.company, connection=self.github, external_id=external_id, label=label
            )
            for external_id, label in (('1001', 'ecolab/api'), ('1002', 'ecolab/web'))
        ]

    def waiting(self):
        return IngestionJob.objects.filter(status=Status.QUEUED)

    def test_creates_a_waiting_job(self):
        job = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.ops.id, self.dev.id])

        self.assertEqual(job.status, Status.QUEUED)
        self.assertEqual(job.item_ids, sorted([self.dev.id, self.ops.id]))

    def test_merges_into_the_waiting_job_of_the_same_connection_and_kind(self):
        first = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.ops.id])

        second = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id, self.ops.id])

        self.assertEqual(second, first)
        first.refresh_from_db()
        self.assertEqual(first.item_ids, sorted([self.dev.id, self.ops.id]))
        self.assertEqual(self.waiting().count(), 1)

    # 대기 Job 이 있으면 INSERT 를 시도하지 않는다. 실패한 INSERT 는 롤백과 dead tuple, id 건너뜀을 남긴다.
    def test_merges_without_trying_an_insert(self):
        enqueue_job(self.company, self.slack, Kind.COLLECT, [self.ops.id])

        with patch.object(
            IngestionJob.objects, 'create', wraps=IngestionJob.objects.create
        ) as create:
            enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])

        create.assert_not_called()

    # 수집(COLLECT)과 처리(PROCESS)는 하는 일이 달라서 합치지 않는다. 연결이 다르면 다른 작업이다.
    def test_kinds_and_connections_wait_separately(self):
        jobs = {
            enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id]),
            enqueue_job(self.company, self.slack, Kind.PROCESS, [self.dev.id]),
            enqueue_job(self.company, self.github, Kind.COLLECT, [self.api.id]),
        }

        self.assertEqual(len(jobs), 3)
        self.assertEqual(self.waiting().count(), 3)

    # 이미 시작한 작업에 item 을 끼우면 이번에도 다음에도 처리되지 않는다. 새 대기 작업으로 남긴다.
    def test_running_job_does_not_take_new_items(self):
        running = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])
        running.status = Status.RUNNING
        running.save(update_fields=['status'])

        waiting = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.ops.id])

        self.assertNotEqual(waiting, running)
        self.assertEqual(waiting.item_ids, [self.ops.id])
        running.refresh_from_db()
        self.assertEqual(running.item_ids, [self.dev.id])

    def test_finished_job_does_not_take_new_items(self):
        done = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])
        done.status = Status.SUCCEEDED
        done.save(update_fields=['status'])

        waiting = enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])

        self.assertNotEqual(waiting, done)
        self.assertEqual(waiting.status, Status.QUEUED)

    # 같은 연결의 다른 레포 이벤트도 대기 중인 수집 작업 하나로 합친다. 예전에는 item 이 정확히 같을 때만 합쳤다.
    def test_github_events_of_one_connection_share_a_waiting_job(self):
        first = handle_github_event(
            'push', {'installation': {'id': 42}, 'repository': {'id': 1001}}
        )
        second = handle_github_event(
            'push', {'installation': {'id': 42}, 'repository': {'id': 1002}}
        )

        self.assertEqual(second, first)
        first.refresh_from_db()
        self.assertEqual(first.item_ids, sorted([self.api.id, self.web.id]))

    @override_settings(INGESTION_RUN_INLINE=False)
    def test_collect_api_returns_the_waiting_job(self):
        owner = User.objects.create_user(
            email='owner@example.com', password='pw', display_name='대표'
        )
        Membership.objects.create(user=owner, company=self.company, role=Membership.Role.OWNER)
        client = APIClient()
        client.force_authenticate(owner)
        url = f'/api/companies/{self.company.id}/ingestion-jobs'

        first = client.post(url, {'provider': 'SLACK', 'itemIds': [self.dev.id]}, format='json')
        second = client.post(url, {'provider': 'SLACK', 'itemIds': [self.ops.id]}, format='json')

        self.assertEqual((first.status_code, second.status_code), (202, 202))
        self.assertEqual(second.data['id'], first.data['id'])
        job = IngestionJob.objects.get(id=first.data['id'])
        self.assertEqual(job.item_ids, sorted([self.dev.id, self.ops.id]))

    # FK 위반처럼 대기 작업 중복이 아닌 무결성 오류는 병합으로 삼키지 않는다.
    def test_other_integrity_errors_are_raised(self):
        with patch.object(IngestionJob.objects, 'create', side_effect=IntegrityError('other')):
            with self.assertRaises(IntegrityError):
                enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])

    # 만들 때마다 대기 작업이 있고, 합치려 할 때마다 Worker 가 가져가 버리면 무한히 돌지 않고 멈춘다.
    def test_gives_up_after_repeated_conflicts(self):
        # psycopg 의 UniqueViolation 처럼 어긴 제약 이름을 diag 에 담은 원인 예외
        class UniqueViolation(Exception):
            diag = SimpleNamespace(constraint_name=QUEUED_CONSTRAINT)

        conflict = IntegrityError('duplicate')
        conflict.__cause__ = UniqueViolation()

        with (
            patch.object(IngestionJob.objects, 'create', side_effect=conflict),
            patch('sources.queue._merge_into_queued', return_value=None) as merge,
        ):
            with self.assertRaises(EnqueueConflict):
                enqueue_job(self.company, self.slack, Kind.COLLECT, [self.dev.id])

        self.assertEqual(merge.call_count, 5)


# 운영 DB 에 이미 중복이 쌓여 있어도 마이그레이션이 실패하지 않고 정리한 뒤 인덱스를 만든다.
class QueueConstraintMigrationTests(TransactionTestCase):
    BEFORE = [('sources', '0013_chunk_trigram_indexes')]
    AFTER = [('sources', '0014_ingestionjob_queue_constraints')]

    # 옮긴 시점의 작업 모델을 돌려준다. 지금 모델은 뒤 마이그레이션에서 생긴 컬럼(lease 등)까지 읽고 쓰므로
    # 옛 스키마에 쓸 수 없다.
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)

        return MigrationExecutor(connection).loader.project_state(targets).apps.get_model(
            'sources', 'IngestionJob'
        )

    def tearDown(self):
        # 테스트가 중간에 실패해도 다음 테스트는 최신 스키마를 쓴다.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_duplicates_are_cleaned_up_before_the_indexes(self):
        # 0013 시점의 작업 모델로 중복을 만든다. 회사·연결·채널 테이블은 그 뒤로 바뀌지 않아 지금 모델을 쓴다.
        Job = self.migrate(self.BEFORE)
        company = Company.objects.create(name='에코랩', code='MIGR0001')
        slack = Connection.objects.create(
            company=company, kind=Connection.Kind.SLACK, bot_token='xoxb-test'
        )
        first, second, third = [
            Item.objects.create(
                company=company, connection=slack, external_id=f'C00{number}', label=f'#ch{number}'
            )
            for number in (1, 2, 3)
        ]
        now = timezone.now()

        def job(item_ids, **extra):
            # 옛 모델의 외래 키에는 지금 모델 인스턴스를 넣을 수 없어 id 로 넘긴다.
            return Job.objects.create(
                company_id=company.id, connection_id=slack.id, item_ids=item_ids, **extra
            )

        oldest = job([first.id])
        newer = job([second.id, first.id])
        newest = job([third.id])
        process = job([first.id], kind=Kind.PROCESS)
        stale = job([first.id], status=Status.RUNNING, started_at=now - timedelta(minutes=40))
        live = job([first.id], status=Status.RUNNING, started_at=now - timedelta(minutes=1))

        self.migrate(self.AFTER)

        for item in (oldest, newer, newest, process, stale, live):
            item.refresh_from_db()
        # 큐 순서를 지키려고 가장 오래된 대기 작업에 합친다.
        self.assertEqual(oldest.status, Status.QUEUED)
        self.assertEqual(oldest.item_ids, sorted([first.id, second.id, third.id]))
        for merged in (newer, newest):
            self.assertEqual(merged.status, Status.FAILED)
            self.assertEqual(merged.errors, [{'scope': 'worker', 'code': 'merged_duplicate'}])
            self.assertIsNotNone(merged.completed_at)
        self.assertEqual(process.status, Status.QUEUED)
        # 가장 최근에 시작한 작업만 살아 있는 Worker 의 것으로 본다.
        self.assertEqual(live.status, Status.RUNNING)
        self.assertEqual(stale.status, Status.FAILED)
        self.assertEqual(stale.errors, [{'scope': 'worker', 'code': 'worker_died'}])
        # 인덱스가 생겼다.
        with self.assertRaises(IntegrityError):
            job([second.id])


class _Rollback(Exception):
    pass


# S3(#156): claim 은 대기 Job 을 claim 인덱스로 찾는다. 이 인덱스가 없으면 플래너가 PK 를 id 순으로 읽다가
# 처음 만나는 QUEUED 를 고르는데, 대기 Job 은 가장 최근 행이라 끝난 Job 이력을 모두 지나야 만난다.
class ClaimIndexTests(TestCase):
    INDEX = 'queued_job_claim_order'

    def test_index_holds_only_queued_jobs_in_id_order(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT pg_get_indexdef(x.indexrelid), x.indisvalid
                FROM pg_index x JOIN pg_class c ON c.oid = x.indexrelid
                WHERE c.relname = %s
                """,
                [self.INDEX],
            )
            row = cursor.fetchone()

        self.assertIsNotNone(row, f'{self.INDEX} 인덱스가 없습니다')
        definition, valid = row
        self.assertIn('sources_ingestionjob USING btree (id)', definition)
        self.assertIn("WHERE ((status)::text = 'QUEUED'::text)", definition)
        # CREATE INDEX CONCURRENTLY 가 도중에 실패하면 INVALID 인덱스가 남고 플래너가 쓰지 않는다.
        self.assertTrue(valid)

    # 실제 claim_job 이 보내는 SQL 을 잡아 실행 계획을 본다.
    def claim_sql(self):
        with CaptureQueriesContext(connection) as queries:
            try:
                with transaction.atomic():
                    self.assertIsNotNone(worker.claim_job())
                    raise _Rollback
            except _Rollback:
                pass

        return next(query['sql'] for query in queries if 'SKIP LOCKED' in query['sql'])

    def test_claim_reads_queued_jobs_through_the_index_not_the_history(self):
        companies = [
            Company.objects.create(name=f'이력{number}', code=f'CLAIM{number:03d}') for number in range(4)
        ]
        now = timezone.now()
        IngestionJob.objects.bulk_create(
            IngestionJob(
                company=companies[number % 4], kind=Kind.PROCESS, status=Status.SUCCEEDED,
                started_at=now, completed_at=now,
            )
            for number in range(5_000)
        )
        # 대기 Job 은 이력보다 id 가 크다. 한 회사는 실행 중이라 그 회사의 대기 Job 은 건너뛴다.
        IngestionJob.objects.create(company=companies[0], kind=Kind.PROCESS, status=Status.RUNNING)
        for company in companies[:3]:
            IngestionJob.objects.create(company=company, kind=Kind.PROCESS)
        with connection.cursor() as cursor:
            cursor.execute('ANALYZE sources_ingestionjob')

        with connection.cursor() as cursor:
            cursor.execute(f'EXPLAIN (FORMAT JSON) {self.claim_sql()}')
            plan = cursor.fetchone()[0]
        plan = json.loads(plan) if isinstance(plan, str) else plan

        def index_names(node):
            if 'Index Name' in node:
                yield node['Index Name']
            for child in node.get('Plans', []):
                yield from index_names(child)

        names = set(index_names(plan[0]['Plan']))
        self.assertIn(self.INDEX, names)
        self.assertNotIn('sources_ingestionjob_pkey', names)
