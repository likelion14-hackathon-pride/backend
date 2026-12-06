"""수집 작업 큐의 동시성 테스트.

Worker 가 여러 개일 때 지켜야 할 불변식을 실제 PostgreSQL 에서 확인한다.

- TestCase 는 테스트 전체를 트랜잭션 하나로 감싸서 다른 연결이 fixture 를 보지 못하고 잠금도 실제와 다르게
  동작한다. 그래서 TransactionTestCase 를 쓰고, 스레드마다 Django 가 따로 여는 DB 연결로 경쟁시킨다.
- 경쟁 구간은 Barrier 로 맞춘다. 모든 스레드가 "확인"을 마친 뒤에야 "실행"으로 넘어가게 해서
  매번 같은 결과가 나오게 한다.
- 처음에는 그때 코드에서 깨지던 불변식에 expectedFailure 를 붙였고, 고친 단계에서 하나씩 지웠다.
"""
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Now
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Membership, User
from cards.generation import CardDraft, Judgement, JudgementResult, generate_cards
from cards.models import InstructionCard
from companies.models import Company
from handbook.drafting import DraftResult, DraftRule, draft_entries
from handbook.models import CompanyScope, HandbookEntry
from handbook.services import seed_default_scopes

from .github_webhook import handle_github_event
from .ingestion import _mark_processed
from .lease import LeaseKeeper, renew
from .models import Connection, Identity, IngestionJob, Item, RawDocument
from .queue import enqueue_job
from .scheduling import enqueue_due_jobs
from .worker import (
    SCHEDULE_LOCK_KEY,
    STALE_AFTER,
    claim_job,
    reap_stale_jobs,
    run_job,
    run_schedule,
    work_forever,
)

# 스레드가 출발선에 모일 때까지 기다리는 최대 시간. 넘으면 테스트 자체가 잘못된 것이다.
START_TIMEOUT = 10

# 경쟁 구간에서 상대를 기다리는 시간. 고친 뒤에는 상대가 이 지점에 오지 않을 수 있어서
# 기다리다 그냥 지나가게 한다.
HOLD_SECONDS = 3

VECTOR = [0.1] * 1536

Status = IngestionJob.Status


class Rendezvous:
    """parties 개 스레드가 모두 도착하거나 HOLD_SECONDS 가 지나면 지나가는 지점."""

    def __init__(self, parties, timeout=HOLD_SECONDS):
        self._barrier = threading.Barrier(parties)
        self._timeout = timeout

    def wait(self):
        try:
            self._barrier.wait(self._timeout)
        except threading.BrokenBarrierError:
            pass


def _close_connection_after(target):
    def run(*args, **kwargs):
        try:
            return target(*args, **kwargs)
        finally:
            # 스레드 연결이 남아 있으면 테스트 DB 를 지우지 못한다.
            connection.close()

    return run


def run_concurrently(*targets):
    """targets 를 스레드 하나씩에서 동시에 시작하고 (결과 목록, 예외 목록)을 돌려준다."""
    results = [None] * len(targets)
    errors = [None] * len(targets)
    start = threading.Barrier(len(targets))

    @_close_connection_after
    def runner(index, target):
        try:
            start.wait(START_TIMEOUT)
            results[index] = target()
        except Exception as exc:
            errors[index] = exc

    threads = [
        threading.Thread(target=runner, args=(index, target))
        for index, target in enumerate(targets)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(START_TIMEOUT * 3)
    if any(thread.is_alive() for thread in threads):
        raise RuntimeError('스레드가 끝나지 않았습니다')

    return results, errors


class Background:
    """함수 하나를 다른 스레드(다른 DB 연결)에서 돌린다. 다른 Worker 프로세스를 흉내 낸다."""

    def __init__(self, target):
        self.result = None
        self.error = None
        self._thread = threading.Thread(target=_close_connection_after(self._run), args=(target,))
        self._thread.start()

    def _run(self, target):
        try:
            self.result = target()
        except Exception as exc:
            self.error = exc

    def join(self):
        self._thread.join(START_TIMEOUT * 3)
        if self._thread.is_alive():
            raise RuntimeError('스레드가 끝나지 않았습니다')


@contextmanager
def hold_before_create(parties):
    """Job 을 INSERT 하기 직전에 모인다. 모든 요청이 "없음"을 확인한 뒤에 만들게 된다."""
    manager = IngestionJob.objects
    original = manager.create
    point = Rendezvous(parties)

    def create(*args, **kwargs):
        point.wait()
        return original(*args, **kwargs)

    with patch.object(manager, 'create', create):
        yield


@contextmanager
def hold_before_insert(model, parties):
    """model 의 새 행을 저장하기 직전에 모인다. 조회 후 생성(get → create) 사이를 벌린다."""
    original = model.save
    point = Rendezvous(parties)

    def save(instance, *args, **kwargs):
        if instance._state.adding:
            point.wait()
        return original(instance, *args, **kwargs)

    with patch.object(model, 'save', save):
        yield


@contextmanager
def blocking_pipeline(stage='classify'):
    """처리 단계를 가짜로 바꾸고 stage 단계에서 멈춘다. entered 가 켜지면 Job 이 그 단계를 실행 중이고,
    release 로 풀어 준다. calls 에 실행한 단계 이름이 차례로 쌓인다. stage=None 이면 멈추지 않는다."""
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def step(name, result):
        def run(*args, **kwargs):
            calls.append(name)
            if name == stage:
                entered.set()
                release.wait(START_TIMEOUT)
            return result

        return run

    with (
        patch('sources.ingestion.has_pending_work', return_value=True),
        patch('sources.ingestion.classify_documents', side_effect=step('classify', (0, []))),
        patch('sources.ingestion.sync_chunks', side_effect=step('chunks', (0, []))),
        patch(
            'sources.ingestion.finalize_entries',
            side_effect=step('finalize', {'translated': 0, 'embedded': 0, 'errors': []}),
        ),
        patch('sources.ingestion.draft_entries', side_effect=step('draft', ([], []))),
        patch('sources.ingestion.generate_cards', side_effect=step('cards', ([], []))),
    ):
        yield SimpleNamespace(entered=entered, release=release, calls=calls)


@contextmanager
def hold_first_saves(parties, when):
    """when(instance, update_fields) 에 맞는 Job 저장 중 처음 parties 번은 서로를 기다린다.
    재시도하는 저장은 기다리지 않아서 진 쪽이 바로 다시 고를 수 있다."""
    original = IngestionJob.save
    point = Rendezvous(parties)
    lock = threading.Lock()
    remaining = [parties]

    def save(instance, *args, **kwargs):
        if when(instance, kwargs.get('update_fields')):
            with lock:
                hold = remaining[0] > 0
                remaining[0] -= 1
            if hold:
                point.wait()
        return original(instance, *args, **kwargs)

    with patch.object(IngestionJob, 'save', save):
        yield


@contextmanager
def pause_save(when):
    """when 에 맞는 Job 저장 직전에 멈춘다. 트랜잭션과 행 잠금을 쥔 채로 멈춘다.
    paused 가 켜지면 멈춘 것이고 resume 으로 풀어 준다."""
    original = IngestionJob.save
    paused = threading.Event()
    resume = threading.Event()

    def save(instance, *args, **kwargs):
        if when(instance, kwargs.get('update_fields')):
            paused.set()
            resume.wait(START_TIMEOUT)
        return original(instance, *args, **kwargs)

    with patch.object(IngestionJob, 'save', save):
        yield paused, resume


# claim_job 이 고른 Job 을 RUNNING 으로 바꾸고 lease 를 주는 저장
def claiming(instance, update_fields):
    return instance.status == Status.RUNNING and 'lease_token' in (update_fields or [])


# enqueue_job 이 대기 Job 에 item 을 합치는 저장
def merging(instance, update_fields):
    return update_fields == ['item_ids']


def wait_for_lock_waiter(timeout=START_TIMEOUT):
    """다른 연결이 잠금을 기다리기 시작할 때까지 기다린다. 기다리는 연결이 생기면 True."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
            time.sleep(0.02)

    return False


class QueueFixtureMixin:
    def setUp(self):
        self.company = Company.objects.create(name='에코랩', code='RACE0001')
        self.slack = Connection.objects.create(
            company=self.company, kind=Connection.Kind.SLACK, bot_token='xoxb-test'
        )
        self.channel = Item.objects.create(
            company=self.company, connection=self.slack, external_id='C001', label='#dev'
        )
        self.github = Connection.objects.create(
            company=self.company, kind=Connection.Kind.GITHUB, external_workspace_id='42'
        )
        self.repo = Item.objects.create(
            company=self.company, connection=self.github, external_id='1001', label='ecolab/api'
        )
        self.push = {'installation': {'id': 42}, 'repository': {'id': 1001}}

    def job(self, item, **extra):
        return IngestionJob.objects.create(
            company=item.company, connection=item.connection, item_ids=[item.id], **extra
        )

    def queued(self, connection, kind=IngestionJob.Kind.COLLECT):
        return IngestionJob.objects.filter(
            company=self.company, connection=connection, kind=kind, status=Status.QUEUED
        )

    def other_company_channel(self):
        other = Company.objects.create(name='다른회사', code='RACE0002')
        other_slack = Connection.objects.create(
            company=other, kind=Connection.Kind.SLACK, bot_token='xoxb-other'
        )
        return Item.objects.create(
            company=other, connection=other_slack, external_id='C900', label='#general'
        )


# I3: 같은 (회사, 연결, 종류)의 QUEUED Job 은 최대 1개이고, 추가 요청은 병합된다.
@tag('concurrency')
class JobCreationRaceTests(QueueFixtureMixin, TransactionTestCase):
    THREADS = 20
    REQUESTS_PER_THREAD = 5

    # T1. 대표가 수집 버튼을 연타하거나 네트워크가 재시도하는 상황.
    @override_settings(INGESTION_RUN_INLINE=False)
    def test_concurrent_collect_requests_leave_one_queued_job(self):
        channels = [self.channel] + [
            Item.objects.create(
                company=self.company, connection=self.slack,
                external_id=f'C{number:03d}', label=f'#ch{number}',
            )
            for number in range(2, 5)
        ]
        owner = User.objects.create_user(
            email='owner@example.com', password='pw', display_name='대표'
        )
        Membership.objects.create(user=owner, company=self.company, role=Membership.Role.OWNER)
        url = f'/api/companies/{self.company.id}/ingestion-jobs'

        def requester(worker):
            def send():
                client = APIClient()
                client.force_authenticate(owner)
                codes = []
                for number in range(self.REQUESTS_PER_THREAD):
                    channel = channels[(worker * self.REQUESTS_PER_THREAD + number) % len(channels)]
                    response = client.post(
                        url, {'provider': 'SLACK', 'itemIds': [channel.id]}, format='json'
                    )
                    codes.append(response.status_code)
                return codes

            return send

        results, errors = run_concurrently(*[requester(worker) for worker in range(self.THREADS)])

        self.assertEqual(errors, [None] * self.THREADS)
        self.assertEqual({code for codes in results for code in codes}, {202})
        queued = self.queued(self.slack)
        self.assertEqual(
            queued.count(), 1,
            f'요청 {self.THREADS * self.REQUESTS_PER_THREAD}회에 QUEUED Job {queued.count()}개',
        )
        # 병합할 때 요청한 채널이 빠지면 안 된다.
        self.assertEqual(set(queued.get().item_ids), {channel.id for channel in channels})

    # T1. 같은 레포의 push 가 짧은 간격으로 들어오는 상황. 조회 후 생성이면 모두 동시에 "없음"을 보고 만든다.
    def test_concurrent_github_events_leave_one_queued_job(self):
        events = 10

        with hold_before_create(events):
            _, errors = run_concurrently(
                *[lambda: handle_github_event('push', self.push)] * events
            )

        self.assertEqual(errors, [None] * events)
        queued = self.queued(self.github)
        self.assertEqual(queued.count(), 1, f'이벤트 {events}개에 QUEUED Job {queued.count()}개')

    # T1. Worker 마다 스케줄러가 돌아서 주기 Job 생성이 동시에 일어나는 상황.
    def test_concurrent_schedulers_enqueue_one_job_per_company(self):
        now = timezone.now()

        with hold_before_create(2):
            _, errors = run_concurrently(
                lambda: enqueue_due_jobs(now), lambda: enqueue_due_jobs(now)
            )

        self.assertEqual(errors, [None, None])
        pending = IngestionJob.objects.filter(
            company=self.company, status__in=(Status.QUEUED, Status.RUNNING)
        )
        self.assertEqual(pending.count(), 1, f'스케줄러 2개가 Job {pending.count()}개 생성')


# I1: 한 Job 은 한 Worker 만 실행한다. I2: 한 회사의 Job 은 동시에 하나만 RUNNING 이다.
@tag('concurrency')
class ClaimRaceTests(QueueFixtureMixin, TransactionTestCase):
    # T2. SKIP LOCKED 회귀 테스트. 지금도 지켜진다.
    def test_one_job_is_claimed_by_exactly_one_worker(self):
        job = self.job(self.channel)

        results, errors = run_concurrently(*[claim_job] * 10)

        self.assertEqual(errors, [None] * 10)
        self.assertEqual([claimed.id for claimed in results if claimed], [job.id])
        job.refresh_from_db()
        self.assertEqual(job.status, Status.RUNNING)

    # T3. 처리 단계는 회사 전체를 대상으로 한다. 같은 회사 Job 이 겹치면 같은 원문을 함께 처리한다.
    def test_same_company_jobs_do_not_run_at_the_same_time(self):
        self.job(self.channel)
        self.job(self.repo)

        results, errors = run_concurrently(claim_job, claim_job)

        self.assertEqual(errors, [None, None])
        running = IngestionJob.objects.filter(company=self.company, status=Status.RUNNING)
        self.assertEqual(running.count(), 1, f'같은 회사 RUNNING {running.count()}개')
        self.assertEqual(sum(claimed is not None for claimed in results), 1)

    # T4. 회사 배타가 다른 회사의 병렬 처리를 막으면 안 된다.
    def test_jobs_of_different_companies_run_in_parallel(self):
        other_channel = self.other_company_channel()
        self.job(self.channel)
        self.job(other_channel)

        results, errors = run_concurrently(claim_job, claim_job)

        self.assertEqual(errors, [None, None])
        self.assertEqual(
            sorted(claimed.company_id for claimed in results if claimed),
            sorted([self.company.id, other_channel.company_id]),
        )
        self.assertEqual(IngestionJob.objects.filter(status=Status.RUNNING).count(), 2)

    # T3. 두 Worker 가 같은 회사의 서로 다른 Job 을 동시에 골라 둘 다 "실행 중인 회사 없음"을 통과한 경우.
    # 늦은 쪽은 uniq_running_job_per_company 에 막혀 롤백하고, 다시 골라 다른 회사 Job 을 집는다.
    def test_claim_that_loses_the_company_race_takes_another_company(self):
        # 오래된 순으로 집으므로 같은 회사 Job 두 개를 먼저 만든다. 두 Worker 가 이 둘을 하나씩 고른다.
        self.job(self.channel)
        self.job(self.repo)
        other_job = self.job(self.other_company_channel())

        with hold_first_saves(2, claiming), self.assertLogs('sources.worker', 'INFO') as logs:
            results, errors = run_concurrently(claim_job, claim_job)

        self.assertEqual(errors, [None, None])
        self.assertEqual(
            IngestionJob.objects.filter(company=self.company, status=Status.RUNNING).count(), 1
        )
        self.assertIn(other_job, results)
        self.assertEqual(sum('다시 고릅니다' in line for line in logs.output), 1)

    # T5. 회사 Job 이 도는 동안 웹훅이 들어오면 새 Job 은 기다렸다가 앞 Job 이 끝난 뒤 실행돼야 한다.
    def test_event_during_running_job_waits_for_it(self):
        running = self.job(self.repo)
        self.assertEqual(claim_job(), running)

        queued = handle_github_event('push', self.push)

        self.assertNotEqual(queued.id, running.id)
        self.assertEqual(queued.status, Status.QUEUED)
        claimed = claim_job()
        self.assertIsNone(
            claimed, f'회사 Job {running.id} 이 RUNNING 인데 Job {getattr(claimed, "id", None)} 을 집음'
        )

        running.status = Status.SUCCEEDED
        running.save(update_fields=['status'])
        self.assertEqual(claim_job(), queued)


# T12: 대기 Job 에 item 을 합치는 것과 Worker 가 그 Job 을 가져가는 것이 겹쳐도 합치려던 item 은 빠지지 않는다.
@tag('concurrency')
class MergeClaimRaceTests(QueueFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.new_channel = Item.objects.create(
            company=self.company, connection=self.slack, external_id='C002', label='#ops'
        )
        self.waiting = enqueue_job(
            self.company, self.slack, IngestionJob.Kind.COLLECT, [self.channel.id]
        )

    def enqueue_new_channel(self):
        return enqueue_job(
            self.company, self.slack, IngestionJob.Kind.COLLECT, [self.new_channel.id]
        )

    # Worker 가 먼저 잠갔다. 병합은 Worker 가 커밋할 때까지 기다렸다가, Job 이 RUNNING 이 된 것을 보고
    # 새 대기 Job 을 만든다. 이미 시작한 Job 에 끼워 넣었다면 새 채널은 이번에도 다음에도 처리되지 않는다.
    def test_merge_after_claim_creates_a_new_waiting_job(self):
        with pause_save(claiming) as (paused, resume):
            worker = Background(claim_job)
            self.assertTrue(paused.wait(START_TIMEOUT))
            request = Background(self.enqueue_new_channel)
            self.assertTrue(wait_for_lock_waiter(), '병합이 Worker 의 행 잠금을 기다리지 않음')
            resume.set()
            worker.join()
            request.join()

        self.assertIsNone(worker.error)
        self.assertIsNone(request.error)
        self.assertEqual(worker.result, self.waiting)
        self.assertEqual(worker.result.item_ids, [self.channel.id])
        self.assertNotEqual(request.result, self.waiting)
        self.assertEqual(request.result.status, Status.QUEUED)
        self.assertEqual(request.result.item_ids, [self.new_channel.id])

    # 병합이 먼저 잠갔다. Worker 는 그 Job 을 건너뛰고, 병합이 끝난 뒤 합친 item 까지 담긴 Job 을 가져간다.
    def test_claim_after_merge_takes_the_merged_items(self):
        with pause_save(merging) as (paused, resume):
            request = Background(self.enqueue_new_channel)
            self.assertTrue(paused.wait(START_TIMEOUT))
            self.assertIsNone(claim_job())
            resume.set()
            request.join()

        self.assertIsNone(request.error)
        self.assertEqual(request.result, self.waiting)
        claimed = claim_job()
        self.assertEqual(claimed, self.waiting)
        self.assertEqual(claimed.item_ids, sorted([self.channel.id, self.new_channel.id]))


# 소유권 테스트에서 쓰는 설정.
# heartbeat 가 도는 Worker: LEASE 1초 동안 다섯 번 연장한다.
LIVE_LEASE = {'JOB_LEASE_SECONDS': 1, 'JOB_HEARTBEAT_SECONDS': 0.2}
# heartbeat 가 멈춘 Worker(일시 정지, DB 와 끊김): 테스트가 끝날 때까지 연장하지 않아 LEASE 0.5초 뒤 만료된다.
STOPPED_HEARTBEAT = {'JOB_LEASE_SECONDS': 0.5, 'JOB_HEARTBEAT_SECONDS': 60}

WORKER_DIED = [{'scope': 'worker', 'code': 'worker_died'}]


def expire_lease(job):
    """DB 시계로 이미 지난 만료 시각을 넣는다. heartbeat 가 끊긴 채 LEASE 가 지난 상태다."""
    IngestionJob.objects.filter(id=job.id).update(lease_expires_at=Now() - timedelta(seconds=1))


def wait_until_lease_expires(job, timeout=START_TIMEOUT):
    """lease 가 DB 시계로 만료될 때까지 기다린다. 다른 연결이 행을 잠가도 읽기는 기다리지 않는다."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if IngestionJob.objects.filter(id=job.id, lease_expires_at__lt=Now()).exists():
            return True
        time.sleep(0.05)

    return False


def wait_for(predicate, timeout=START_TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)

    return False


@contextmanager
def held_transaction(target):
    """다른 연결에서 target 을 트랜잭션 안에서 실행하고 커밋하지 않은 채 멈춘다. 행 잠금을 쥔 상태다.
    빠져나오면 커밋하고, 돌려준 Background 의 result 에 target 의 결과가 담긴다."""
    held = threading.Event()
    release = threading.Event()

    def run():
        with transaction.atomic():
            result = target()
            held.set()
            release.wait(START_TIMEOUT)
        return result

    other = Background(run)
    if not held.wait(START_TIMEOUT):
        other.join()
        raise RuntimeError(f'트랜잭션을 시작하지 못했습니다: {other.error!r}')
    try:
        yield other
    finally:
        release.set()
        other.join()


# I4: 소유권을 잃은 Worker 는 Job 상태와 마무리 커밋을 쓰지 못한다.
# I5: 살아 있는 Worker 의 Job 은 시간만으로 실패 처리되지 않는다.
# I6: 죽은 Worker 의 Job 은 정해진 시간 안에 정리되고 그 회사의 작업이 다시 흐른다.
@tag('concurrency')
class JobOwnershipTests(QueueFixtureMixin, TransactionTestCase):
    def run_in_other_worker(self):
        return Background(lambda: run_job(claim_job()))

    def changed_document(self):
        return RawDocument.objects.create(
            company=self.company, item=self.channel, external_ref='1.1',
            raw_text='배포 전에 공지 채널에 남겨 주세요', content_hash='1'.ljust(64, '0'),
            occurred_at=timezone.now(), sync_state=RawDocument.SyncState.CHANGED,
        )

    # T6. 채널이 많으면 수집만 30분을 넘길 수 있다. 예전 reaper 는 시작 후 30분(STALE_AFTER)이 지나면
    # 살아 있는 Worker 의 Job 도 실패로 바꿨다. 이제 lease 가 있는 Job 은 시작 시각을 보지 않는다.
    def test_live_worker_job_is_not_failed_by_elapsed_time(self):
        job = self.job(self.channel, kind=IngestionJob.Kind.PROCESS)

        with blocking_pipeline() as pipeline:
            worker = self.run_in_other_worker()
            try:
                self.assertTrue(pipeline.entered.wait(START_TIMEOUT))
                # 다른 스케줄러가 STALE_AFTER 뒤에 reaper 를 돌린 상황. 시계를 앞으로 돌려서 흉내 낸다.
                self.assertEqual(
                    reap_stale_jobs(timezone.now() + STALE_AFTER + timedelta(seconds=1)), 0
                )
                job.refresh_from_db()
                self.assertEqual(
                    job.status, Status.RUNNING,
                    f'Worker 가 실행 중인데 {job.status} {job.errors} 로 바뀜',
                )
            finally:
                pipeline.release.set()
                worker.join()

        self.assertIsNone(worker.error)

    # T6. heartbeat 가 lease 를 계속 미뤄서, LEASE 의 3배 동안 reaper 를 계속 돌려도 정리되지 않는다.
    @override_settings(**LIVE_LEASE)
    def test_heartbeat_keeps_a_long_job_alive(self):
        job = self.job(self.channel, kind=IngestionJob.Kind.PROCESS)

        with blocking_pipeline() as pipeline:
            worker = self.run_in_other_worker()
            try:
                self.assertTrue(pipeline.entered.wait(START_TIMEOUT))
                job.refresh_from_db()
                first_expiry = job.lease_expires_at
                reaped = 0
                deadline = time.monotonic() + 3 * LIVE_LEASE['JOB_LEASE_SECONDS']
                while time.monotonic() < deadline:
                    reaped += reap_stale_jobs()
                    time.sleep(0.1)
                job.refresh_from_db()
                self.assertEqual((reaped, job.status), (0, Status.RUNNING))
                self.assertGreater(job.lease_expires_at, first_expiry)
            finally:
                pipeline.release.set()
                worker.join()

        self.assertIsNone(worker.error)
        job.refresh_from_db()
        self.assertEqual(job.status, Status.SUCCEEDED)

    # T7. Worker 가 죽어 heartbeat 가 끊겼다. lease 가 만료되기 전에는 그대로 두고, 만료되면 정리해서
    # 회사 배타를 푼다. 같은 회사의 다음 Job 이 실행된다.
    def test_expired_lease_is_reaped_and_the_company_moves_on(self):
        dead = self.job(self.channel)
        self.assertEqual(claim_job(), dead)
        waiting = self.job(self.repo)
        self.assertIsNone(claim_job())
        self.assertEqual(reap_stale_jobs(), 0)

        expire_lease(dead)

        self.assertEqual(reap_stale_jobs(), 1)
        dead.refresh_from_db()
        self.assertEqual((dead.status, dead.errors), (Status.FAILED, WORKER_DIED))
        self.assertEqual(claim_job(), waiting)

    # T10. 일시 정지한 Worker 가 LEASE 를 넘겨 정리되고, 회사의 다음 Job 이 다른 Worker 에서 시작됐다.
    # 원래 Worker 가 깨어나면 진행률을 쓰려다 0행이 되어 멈춘다. 다음 단계(LLM 호출)도 실행하지 않는다.
    @override_settings(**STOPPED_HEARTBEAT)
    def test_worker_that_lost_its_lease_stops_before_the_next_stage(self):
        job = self.job(self.channel, kind=IngestionJob.Kind.PROCESS)
        changed = self.changed_document()

        with (
            blocking_pipeline('classify') as pipeline,
            self.assertLogs('sources.worker', 'WARNING') as logs,
        ):
            worker = self.run_in_other_worker()
            try:
                self.assertTrue(pipeline.entered.wait(START_TIMEOUT))
                self.assertTrue(wait_until_lease_expires(job))
                self.assertEqual(reap_stale_jobs(), 1)
                next_job = self.job(self.repo)
                self.assertEqual(claim_job(), next_job)
            finally:
                pipeline.release.set()
                worker.join()

        self.assertIsNone(worker.error)
        job.refresh_from_db()
        changed.refresh_from_db()
        next_job.refresh_from_db()
        # 진행률도 reaper 가 쓴 100 그대로다. 깨어난 Worker 의 분류 완료(50) 기록은 0행이었다.
        self.assertEqual((job.status, job.errors, job.progress), (Status.FAILED, WORKER_DIED, 100))
        self.assertEqual(changed.sync_state, RawDocument.SyncState.CHANGED)
        self.assertEqual(pipeline.calls, ['classify'])
        self.assertEqual(next_job.status, Status.RUNNING)
        self.assertEqual(sum('소유권을 잃어' in line for line in logs.output), 1)

    # T10. claim 직후 멈춰 runner 를 시작하기 전에 정리됐다. runner 가 시작하면서 RUNNING 을 다시 저장하면
    # 정리된 Job 을 되살리고 처리 단계를 모두 돈다. 시작할 때도 주인인지만 확인한다.
    def test_job_reaped_before_the_runner_starts_is_not_revived(self):
        job = claim_job_of(self.job(self.channel, kind=IngestionJob.Kind.PROCESS))
        expire_lease(job)
        self.assertEqual(reap_stale_jobs(), 1)

        with blocking_pipeline(stage=None) as pipeline, self.assertLogs('sources.worker', 'WARNING'):
            run_job(job)

        job.refresh_from_db()
        self.assertEqual((job.status, job.errors), (Status.FAILED, WORKER_DIED))
        self.assertEqual(pipeline.calls, [])

    # T10 (P4). 마지막 단계 도중에 정리됐다. 깨어난 Worker 가 마무리하면서 FAILED 를 SUCCEEDED 로 덮어쓰고
    # 회사 전체의 CHANGED 원문을 처리 완료로 바꾸던 문제. 마무리 커밋이 주인인지 확인하고 둘 다 쓰지 않는다.
    @override_settings(**STOPPED_HEARTBEAT)
    def test_reaped_job_is_not_overwritten_by_its_old_worker(self):
        job = self.job(self.channel, kind=IngestionJob.Kind.PROCESS)
        changed = self.changed_document()

        with blocking_pipeline('cards') as pipeline:
            worker = self.run_in_other_worker()
            try:
                self.assertTrue(pipeline.entered.wait(START_TIMEOUT))
                self.assertTrue(wait_until_lease_expires(job))
                self.assertEqual(reap_stale_jobs(), 1)
            finally:
                pipeline.release.set()
                worker.join()

        self.assertIsNone(worker.error)
        job.refresh_from_db()
        changed.refresh_from_db()
        self.assertEqual(
            (job.status, job.errors, changed.sync_state),
            (Status.FAILED, WORKER_DIED, RawDocument.SyncState.CHANGED),
        )
        self.assertEqual(pipeline.calls, ['classify', 'chunks', 'finalize', 'draft', 'cards'])

    # 반대 순서. 마무리 커밋이 Job 행을 먼저 잠갔다. 그 사이 lease 가 만료돼 reaper 가 돌면 행 잠금을 기다렸다가,
    # 커밋 뒤 상태가 SUCCEEDED 로 바뀐 것을 보고 건너뛴다. 완료 기록과 처리 완료 표시가 모두 남는다.
    @override_settings(**STOPPED_HEARTBEAT)
    def test_reaper_waits_for_the_final_commit_and_skips_it(self):
        job = self.job(self.channel, kind=IngestionJob.Kind.PROCESS)
        changed = self.changed_document()
        committing = threading.Event()
        resume = threading.Event()

        def mark_processed(company_id):
            committing.set()
            resume.wait(START_TIMEOUT)
            _mark_processed(company_id)

        with (
            blocking_pipeline(stage=None),
            patch('sources.ingestion._mark_processed', side_effect=mark_processed),
        ):
            worker = self.run_in_other_worker()
            try:
                self.assertTrue(committing.wait(START_TIMEOUT))
                self.assertTrue(wait_until_lease_expires(job))
                reaper = Background(reap_stale_jobs)
                try:
                    self.assertTrue(
                        wait_for_lock_waiter(), 'reaper 가 마무리 커밋의 행 잠금을 기다리지 않음'
                    )
                finally:
                    resume.set()
                    reaper.join()
            finally:
                resume.set()
                worker.join()

        self.assertIsNone(worker.error)
        self.assertIsNone(reaper.error)
        self.assertEqual(reaper.result, 0)
        job.refresh_from_db()
        changed.refresh_from_db()
        self.assertEqual(
            (job.status, changed.sync_state),
            (Status.SUCCEEDED, RawDocument.SyncState.CURRENT),
        )

    # T11. 만료 직전의 lease 를 heartbeat 와 reaper 가 동시에 건드린다. heartbeat 가 먼저 커밋하면
    # reaper 는 행 잠금을 기다렸다가 조건을 다시 평가해(만료 시각이 미뤄짐) 0행이 된다.
    def test_renewal_that_commits_first_wins_over_the_reaper(self):
        job = claim_job_of(self.job(self.channel))
        expire_lease(job)

        with held_transaction(lambda: renew(job)) as heartbeat:
            reaper = Background(reap_stale_jobs)
            self.assertTrue(wait_for_lock_waiter(), 'reaper 가 heartbeat 의 행 잠금을 기다리지 않음')
        reaper.join()

        self.assertEqual((heartbeat.error, reaper.error), (None, None))
        self.assertEqual((heartbeat.result, reaper.result), (True, 0))
        job.refresh_from_db()
        self.assertEqual(job.status, Status.RUNNING)

    # T11. reaper 가 먼저 커밋하면 heartbeat 는 0행(RUNNING 이 아님)이 되어 소유권을 잃었다고 본다.
    def test_reaper_that_commits_first_wins_over_the_renewal(self):
        job = claim_job_of(self.job(self.channel))
        expire_lease(job)

        with held_transaction(reap_stale_jobs) as reaper:
            heartbeat = Background(lambda: renew(job))
            self.assertTrue(wait_for_lock_waiter(), 'heartbeat 가 reaper 의 행 잠금을 기다리지 않음')
        heartbeat.join()

        self.assertEqual((heartbeat.error, reaper.error), (None, None))
        self.assertEqual((reaper.result, heartbeat.result), (1, False))
        job.refresh_from_db()
        self.assertEqual((job.status, job.errors), (Status.FAILED, WORKER_DIED))


def claim_job_of(job):
    claimed = claim_job()
    if claimed != job:
        raise AssertionError(f'Job {job.id} 대신 {claimed} 을 집음')

    return claimed


@tag('concurrency')
class LeaseKeeperTests(QueueFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.claimed = claim_job_of(self.job(self.channel))

    # heartbeat 는 프로세스가 살아 있다는 것만 알려 준다. 어딘가에 매달린 Job 이 회사의 다음 Job 을
    # 영원히 막지 않도록, 최대 실행 시간이 지나면 연장을 멈춰 reaper 가 정리하게 한다.
    @override_settings(
        JOB_LEASE_SECONDS=0.5, JOB_HEARTBEAT_SECONDS=0.1, JOB_MAX_RUNTIME_SECONDS=0.3
    )
    def test_stops_renewing_after_the_max_runtime(self):
        with (
            self.assertLogs('sources.lease', 'WARNING') as logs,
            LeaseKeeper(self.claimed),
        ):
            self.assertTrue(wait_until_lease_expires(self.claimed))
            self.assertEqual(reap_stale_jobs(), 1)

        self.assertIn('최대 실행 시간', logs.output[0])

    # 다른 쪽(reaper)이 정리한 뒤의 연장은 0행이다. lost 로 알린다.
    @override_settings(JOB_LEASE_SECONDS=1, JOB_HEARTBEAT_SECONDS=0.1)
    def test_notices_a_lease_taken_by_the_reaper(self):
        expire_lease(self.claimed)
        self.assertEqual(reap_stale_jobs(), 1)

        with LeaseKeeper(self.claimed) as keeper:
            self.assertTrue(keeper.lost.wait(START_TIMEOUT))

    # 작업마다 스레드가 DB 연결을 하나 연다. 끝날 때 닫지 않으면 작업 수만큼 연결이 쌓인다.
    @override_settings(JOB_LEASE_SECONDS=1, JOB_HEARTBEAT_SECONDS=0.1)
    def test_closes_its_connection_when_the_job_ends(self):
        backends = []

        def renew_and_record(job):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_backend_pid()')
                backends.append(cursor.fetchone()[0])
            return renew(job)

        with patch('sources.lease.renew', side_effect=renew_and_record):
            with LeaseKeeper(self.claimed):
                self.assertTrue(wait_for(lambda: backends))

        def closed():
            with connection.cursor() as cursor:
                cursor.execute('SELECT count(*) FROM pg_stat_activity WHERE pid = %s', [backends[0]])
                return cursor.fetchone()[0] == 0

        self.assertTrue(wait_for(closed), f'heartbeat 연결(pid {backends[0]})이 남아 있음')


def _try_schedule_lock():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [SCHEDULE_LOCK_KEY])
        acquired = cursor.fetchone()[0]
        if acquired:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [SCHEDULE_LOCK_KEY])

    return acquired


def schedule_lock_is_free():
    """다른 프로세스(연결)가 지금 스케줄 잠금을 잡을 수 있는가."""
    other = Background(_try_schedule_lock)
    other.join()
    if other.error:
        raise other.error

    return other.result


@contextmanager
def schedule_running_elsewhere():
    """다른 프로세스가 스케줄 한 바퀴를 도는 중인 상태. 다른 연결에서 같은 advisory lock 을 쥐고 있는다."""
    held = threading.Event()
    release = threading.Event()

    def hold():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_lock(%s)', [SCHEDULE_LOCK_KEY])
        held.set()
        release.wait(START_TIMEOUT)
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [SCHEDULE_LOCK_KEY])

    holder = Background(hold)
    if not held.wait(START_TIMEOUT):
        raise RuntimeError('잠금을 잡지 못했습니다')
    try:
        yield
    finally:
        release.set()
        holder.join()


@tag('concurrency')
class ScheduleRaceTests(TransactionTestCase):
    # T8. 스케줄을 포함한 Worker(run_jobs 기본값) 두 개가 동시에 큐가 비어도 한 바퀴는 한쪽만 돈다.
    # 예전에는 둘 다 돌아 같은 질문에 Slack 조회와 판정 LLM 호출이 중복됐다.
    # 먼저 잠금을 잡은 쪽이 답장 회수에서 상대를 기다리는 동안, 상대는 잠금을 못 잡고 이번 주기를 건너뛴다.
    def test_schedule_runs_once_when_two_workers_go_idle_together(self):
        point = Rendezvous(2)

        def collect(now):
            point.wait()
            return 0

        with patch('sources.worker.collect_pending_answers', side_effect=collect) as collect_mock:
            _, errors = run_concurrently(
                *[lambda: work_forever(idle_seconds=0, stop_after_idle=1)] * 2
            )

        self.assertEqual(errors, [None, None])
        self.assertEqual(
            collect_mock.call_count, 1, f'답장 회수가 {collect_mock.call_count}번 실행됨'
        )

    # 스케줄러를 실수로 둘 띄웠거나 스케줄을 포함한 Worker 와 함께 돌 때. 기다리지 않고 이번 주기를 건너뛴다.
    def test_round_is_skipped_while_another_process_runs_it(self):
        with patch('sources.worker._run_schedule', return_value=[]) as schedule:
            with schedule_running_elsewhere():
                self.assertIsNone(run_schedule(timezone.now()))
                schedule.assert_not_called()

            self.assertEqual(run_schedule(timezone.now()), [])
            schedule.assert_called_once()

    # 한 바퀴가 실패해도 잠금을 풀어 다음 주기를 막지 않는다.
    def test_lock_is_released_when_a_round_fails(self):
        with patch('sources.worker._run_schedule', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                run_schedule(timezone.now())

        self.assertTrue(schedule_lock_is_free())

    # 세션 잠금이라 한 바퀴가 끝나면 바로 풀린다. 쥐고 있으면 다음 주기의 다른 프로세스가 영영 못 돈다.
    def test_lock_is_held_only_during_the_round(self):
        during = []

        def round_(now):
            during.append(schedule_lock_is_free())
            return []

        with patch('sources.worker._run_schedule', side_effect=round_):
            run_schedule(timezone.now())

        self.assertEqual(during, [False])
        self.assertTrue(schedule_lock_is_free())


# T9. 회사 배타가 필요한 근거. 같은 회사 처리를 두 Worker 가 동시에 하면 생기는 일을 그대로 단언한다.
# 이 함수들은 이후 단계에서도 바뀌지 않는다. 막는 것은 claim 의 회사 배타다.
@tag('concurrency')
@override_settings(OPENAI_API_KEY='test-key')
class SameCompanyProcessingTests(TransactionTestCase):
    def setUp(self):
        self.company = Company.objects.create(name='에코랩', code='RACE0003')
        seed_default_scopes(self.company)
        self.project = CompanyScope.objects.create(
            company=self.company, kind=CompanyScope.Kind.PROJECT, name='결제 시스템'
        )
        self.slack = Connection.objects.create(
            company=self.company, kind=Connection.Kind.SLACK, bot_token='xoxb-test'
        )
        self.channel = Item.objects.create(
            company=self.company, connection=self.slack,
            external_id='C001', label='#dev', scope=self.project,
        )
        self.requester = Identity.objects.create(
            company=self.company, connection=self.slack,
            external_user_id='U002', external_handle='홍길동',
        )

    def document(self, ref, text, **extra):
        return RawDocument.objects.create(
            company=self.company, item=self.channel, external_ref=ref,
            author_identity=self.requester, raw_text=text,
            content_hash=ref.ljust(64, '0'), permalink=f'https://slack/{ref}', **extra
        )

    # InstructionCard.document 에는 유니크 제약이 없다. update_or_create 의 조회와 생성 사이에
    # 다른 Worker 가 끼어들면 같은 지시의 카드가 두 장 생긴다.
    def test_two_workers_create_two_cards_for_one_instruction(self):
        document = self.document(
            '1.1', '결제 실패 로그 좀 봐주실 수 있을까요? 내일 오전까지면 좋겠어요',
            occurred_at=timezone.now(),
        )
        judged = JudgementResult(judgements=[
            Judgement(index=0, asked_of='개발팀', reason='끝나는 일입니다', is_instruction=True),
        ])
        card = CardDraft(
            purpose='결제 실패 로그의 원인을 파악한다', purpose_en='Find the cause',
            deliverable='', deliverable_en='', deadline_text='', deadline_text_en='',
            deadline_at='', is_deadline_inferred=False, urgency='SOON',
            tone_note='', tone_note_en='', steps=[], blanks=[], tone_cases=[],
        )

        def parse(**kwargs):
            parsed = judged if kwargs['response_format'] is JudgementResult else card
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed))])

        with (
            patch('cards.generation.OpenAI') as client,
            patch('cards.generation.answer_blanks'),
            hold_before_insert(InstructionCard, 2),
        ):
            client.return_value.chat.completions.parse.side_effect = parse
            client.return_value.embeddings.create.return_value = SimpleNamespace(
                data=[SimpleNamespace(embedding=VECTOR)]
            )
            _, errors = run_concurrently(
                lambda: generate_cards(self.company), lambda: generate_cards(self.company)
            )

        self.assertEqual(errors, [None, None])
        self.assertEqual(InstructionCard.objects.filter(document=document).count(), 2)

    # 초안은 dedupe_key 로 조회한 뒤 만든다. 동시에 만들면 uniq_entry_dedupe_key 위반이 나고
    # draft_entries 는 이를 잡지 않아서, Job 안이었다면 run_job 이 unexpected_error 로 실패시킨다.
    def test_two_workers_drafting_the_same_rule_raise_integrity_error(self):
        text = '배포는 금요일 오후에는 하지 않는 걸로 합시다'
        self.document('100.1', text, classified_as='INSTRUCTION',
                      occurred_at=self.slack.created_at - timedelta(seconds=1))
        rules = DraftResult(rules=[DraftRule(
            title='금요일 오후 배포 금지', title_en='No deploys on Friday afternoon',
            body='배포는 금요일 오후에 하지 않습니다.', confidence='HIGH',
            citations=[{'index': 0, 'quote': text}],
        )])
        completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=rules))])

        with (
            patch('handbook.drafting.OpenAI') as client,
            hold_before_insert(HandbookEntry, 2),
        ):
            client.return_value.chat.completions.parse.return_value = completion
            _, errors = run_concurrently(
                lambda: draft_entries(self.company), lambda: draft_entries(self.company)
            )

        failed = [error for error in errors if error is not None]
        self.assertEqual(len(failed), 1, errors)
        self.assertIsInstance(failed[0], IntegrityError)
        self.assertIn('uniq_entry_dedupe_key', str(failed[0]))
        self.assertEqual(HandbookEntry.objects.filter(company=self.company).count(), 1)
