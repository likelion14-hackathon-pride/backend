import logging
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Now
from django.utils import timezone

from cards.todos import purge_done
from qna.services import collect_pending_answers

from .github_ingestion import run_github_ingestion
from .ingestion import run_ingestion
from .lease import LeaseKeeper, LeaseLost, grant, update_owned
from .local_ingestion import run_local_ingestion
from .models import Connection, IngestionJob, Item
from .queue import RUNNING_CONSTRAINT, violated_constraint
from .scheduling import enqueue_due_jobs

logger = logging.getLogger(__name__)

IDLE_SECONDS = 3

# 밀린 작업을 큐에 넣는 주기. 큐 확인만큼 자주 할 일이 아니다.
SCHEDULE_EVERY = timedelta(seconds=60)

# 스케줄 한 바퀴를 DB 전체에서 한 프로세스만 돌게 하는 advisory lock 키.
# 키는 DB 하나를 같이 쓰는 모든 연결이 공유한다. 다른 곳에서 advisory lock 을 쓰게 되면 이 값과 겹치지 않게 한다.
# pg_locks 에서 locktype='advisory', objid=1001 로 보인다.
SCHEDULE_LOCK_KEY = 1001

# 같은 회사 작업을 두고 다른 워커와 부딪혔을 때 다시 고르는 횟수. 한 번 지면 그 회사는 RUNNING 이 보여서
# 건너뛰므로, 회사가 다른 워커 수만큼 연달아 부딪히지 않는 한 두 번째에 끝난다.
CLAIM_ATTEMPTS = 3

# lease 가 없는 RUNNING 작업(lease 컬럼이 생기기 전에 시작했거나 claim 을 거치지 않음)은 이보다 오래되면
# 워커가 죽은 것으로 본다. lease 가 있는 작업은 시작 시각이 아니라 lease 만료로 판단한다.
STALE_AFTER = timedelta(minutes=30)


# 워커가 죽은 작업의 조건. 워커가 중간에 내려가면 status 가 RUNNING 에 멈춘 채 아무도 손대지 않는다.
# 화면에서는 영원히 진행 중으로 보이고, 회사의 다음 작업도 회사 배타에 막혀 멈춘다.
#
# lease 가 있으면 만료 시각이 지났는지만 본다. 살아 있는 워커는 heartbeat 로 계속 미루므로 오래 걸려도
# 정리되지 않는다. 비교는 DB 시계(now())로 한다.
# lease 가 없는 이전 행은 예전 규칙대로 시작 시각만 본다. started_at 이 비어 있는 작업도 거둔다.
# started_at 컬럼이 생기기 전에 만들어진 행이 RUNNING 으로 남아 있으면 started_at__lt 는 NULL 을 걸러 내므로
# 영원히 정리되지 않는다.
def _dead(now):
    cutoff = now - STALE_AFTER
    legacy = Q(started_at__lt=cutoff) | Q(started_at__isnull=True, created_at__lt=cutoff)

    return Q(lease_expires_at__lt=Now()) | Q(legacy, lease_expires_at__isnull=True)


def reap_stale_jobs(now=None):
    dead = _dead(now or timezone.now())
    candidates = IngestionJob.objects.filter(dead, status=IngestionJob.Status.RUNNING).only(
        'id', 'company_id'
    )

    return sum(_reap(job, dead) for job in candidates)


# 한 작업을 한 문장(조건부 UPDATE)으로 정리한다. 후보를 고른 뒤 heartbeat 가 연장했거나 원래 워커가
# 마무리했으면, PostgreSQL 이 행 잠금을 잡은 뒤 조건을 다시 평가해 0행이 된다. 둘 중 하나만 반영된다.
# 원래 워커가 다시 깨어나도 token 조건에 막혀 이 결과를 덮어쓰지 못한다(sources.lease).
# 만료된 작업을 다시 큐에 넣지는 않는다. 계속 죽는 작업이 무한히 재시도되지 않게 기존 재시도 정책에 맡긴다.
def _reap(job, dead):
    reaped = IngestionJob.objects.filter(
        dead, id=job.id, status=IngestionJob.Status.RUNNING
    ).update(
        status=IngestionJob.Status.FAILED,
        errors=[{'scope': 'worker', 'code': 'worker_died'}],
        progress=100,
        completed_at=timezone.now(),
    )
    if reaped:
        logger.warning('워커가 죽은 작업을 실패로 정리합니다 job=%s', job.id)

    return reaped


# skip_locked 덕분에 워커를 여러 개 띄워도 같은 작업을 두 번 잡지 않는다.
#
# 한 회사의 작업은 하나씩만 돈다(uniq_running_job_per_company). 실행 중인 회사의 작업은 처음부터 고르지 않는다.
# 다만 두 워커가 같은 회사의 서로 다른 작업을 동시에 고르면, 둘 다 상대의 RUNNING 이 커밋되기 전이라 이 조건을
# 통과한다. 그때는 인덱스가 늦은 쪽의 UPDATE 를 앞쪽 커밋까지 기다리게 했다가 실패시킨다. 진 쪽은 롤백하고
# 다시 고르는데, 이번에는 상대의 RUNNING 이 보이므로 그 회사를 건너뛰고 다른 회사 작업을 집는다.
def claim_job():
    for _ in range(CLAIM_ATTEMPTS):
        try:
            with transaction.atomic():
                running = IngestionJob.objects.filter(
                    company_id=OuterRef('company_id'),
                    status=IngestionJob.Status.RUNNING,
                )
                job = (
                    IngestionJob.objects.select_for_update(skip_locked=True)
                    .filter(~Exists(running), status=IngestionJob.Status.QUEUED)
                    .order_by('id')
                    .first()
                )
                if job is None:
                    return None

                job.status = IngestionJob.Status.RUNNING
                job.started_at = timezone.now()
                # 소유권(lease)도 같은 트랜잭션에서 받는다. 만료 시각은 DB 시계로 계산해 저장하고 읽어 온다.
                lease_fields = grant(job)
                job.save(update_fields=['status', 'started_at', *lease_fields])
                job.refresh_from_db(fields=['lease_expires_at'])

            return job
        except IntegrityError as error:
            if violated_constraint(error) != RUNNING_CONSTRAINT:
                raise
            logger.info(
                '같은 회사 작업이 먼저 시작돼 다시 고릅니다 job=%s company=%s',
                job.id, job.company_id,
            )

    return None


# 소유권이 없으면 LeaseLost. 스케줄러가 이미 정리한 결과를 덮어쓰지 않는다.
def _fail(job, code):
    return update_owned(
        job,
        status=IngestionJob.Status.FAILED,
        errors=[{'scope': 'worker', 'code': code}],
        progress=100,
        completed_at=timezone.now(),
    )


# 소유권을 잃은 작업. 스케줄러가 이미 실패로 정리했고, 회사의 다음 작업이 다른 워커에서 돌고 있을 수 있다.
# 상태도 마무리 기록도 쓰지 않고 멈춘다. 이 로그 한 줄이 fencing 으로 멈춘 작업 하나다.
def _lease_lost(job):
    logger.warning('소유권을 잃어 작업을 멈춥니다. 상태와 마무리 기록은 쓰지 않습니다 job=%s', job.id)


# 여기서 예외가 새어 나가면 워커 루프가 죽고 큐가 멈춘다. 전부 잡아서 작업만 실패시킨다.
# 실행하는 동안 다른 스레드가 lease 를 연장한다.
def run_job(job):
    with LeaseKeeper(job):
        try:
            return _run_job(job)
        except LeaseLost:
            _lease_lost(job)
            return job


def _run_job(job):
    items = list(
        Item.objects.filter(
            company_id=job.company_id,
            id__in=job.item_ids or [],
            removed_at__isnull=True,
        ).select_related('connection')
    )
    if not items:
        # 기존 Slack 작업이 연결 삭제로 실패한 경우의 오류 코드는 유지한다.
        connection_exists = Connection.objects.filter(
            company_id=job.company_id,
            kind=Connection.Kind.SLACK,
            disconnected_at__isnull=True,
        ).exists()
        return _fail(job, 'source_item_not_found' if connection_exists else 'slack_not_connected')

    connection_ids = {item.connection_id for item in items}
    if len(connection_ids) != 1:
        return _fail(job, 'mixed_source_connections')

    connection = items[0].connection
    if connection.disconnected_at is not None:
        return _fail(job, 'source_not_connected')

    if connection.kind == Connection.Kind.GITHUB:
        runner = run_github_ingestion
    elif connection.kind == Connection.Kind.SLACK:
        runner = run_ingestion
    elif connection.kind == Connection.Kind.LOCAL:
        runner = run_local_ingestion
    else:
        return _fail(job, 'source_not_supported')

    active_connection = Connection.objects.filter(
        id=connection.id,
        company_id=job.company_id,
        disconnected_at__isnull=True,
    ).first()
    if active_connection is None:
        return _fail(job, 'source_not_connected')

    # 시작만 있고 종료가 없는 job id 가 곧 멈춘 지점이다.
    logger.info(
        '작업 시작 job=%s kind=%s company=%s source=%s items=%d',
        job.id, job.kind, job.company_id, connection.kind, len(items),
    )
    started = time.monotonic()
    try:
        result = runner(job, active_connection)
    except LeaseLost:
        raise
    except Exception:
        logger.exception(
            '수집 작업 실패 job=%s 소요=%.1fs', job.id, time.monotonic() - started
        )
        return _fail(job, 'unexpected_error')

    logger.info(
        '작업 종료 job=%s status=%s 소요=%.1fs',
        job.id, getattr(result, 'status', None), time.monotonic() - started,
    )

    return result


def drain(limit=None):
    processed = 0
    while limit is None or processed < limit:
        job = claim_job()
        if job is None:
            break
        run_job(job)
        processed += 1

    return processed


# 답장 회수가 터져도 큐잉까지 같이 멈추면 안 된다.
def _collect_answers(now):
    try:
        return collect_pending_answers(now)
    except Exception:
        logger.exception('답장 회수 실패')

        return 0


# 주기 정리와 큐잉. 새로 넣은 작업 목록을 돌려준다. 직접 부르지 말고 run_schedule 을 거친다.
def _run_schedule(now):
    started = time.monotonic()
    reaped = reap_stale_jobs(now)
    purged = purge_done(now)
    answers = _collect_answers(now)
    jobs = enqueue_due_jobs(now)
    for job in jobs:
        logger.info('주기 작업을 큐에 넣었습니다 job=%s kind=%s', job.id, job.kind)

    elapsed = time.monotonic() - started
    logger.info(
        '스케줄링 완료 reap=%d purge=%d answer=%d enqueue=%d 소요=%.1fs',
        reaped, purged, answers, len(jobs), elapsed,
    )
    # 한 바퀴가 주기보다 오래 걸리면 정리가 큐잉을 따라가지 못한다는 뜻이다.
    # 예전에는 이 상태에서 sleep 에 영영 닿지 못하고 CPU 를 100% 물고 돌았다.
    if elapsed >= SCHEDULE_EVERY.total_seconds():
        logger.warning(
            '스케줄링이 주기(%ds)보다 오래 걸립니다 소요=%.1fs',
            SCHEDULE_EVERY.total_seconds(), elapsed,
        )

    return jobs


def _unlock_schedule():
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_unlock(%s)', [SCHEDULE_LOCK_KEY])
    except DatabaseError:
        # 연결이 끊겨 풀지 못했다면 세션이 끝나면서 잠금도 이미 풀렸다.
        logger.warning('스케줄 잠금을 풀지 못했습니다. 연결이 끊긴 경우 잠금도 함께 풀렸습니다')


# 세션 advisory lock 이다. 한 바퀴에는 Slack 조회와 판정 LLM 호출이 들어 있어 트랜잭션 하나로 묶을 수 없다
# (트랜잭션 잠금은 그동안 트랜잭션을 열어 둬야 한다). 기다리지 않고(try) 바로 결과를 받는다.
# 예외가 나도 finally 에서 풀고, 프로세스가 죽어 연결이 끊기면 PostgreSQL 이 풀어 준다.
@contextmanager
def _schedule_lock():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [SCHEDULE_LOCK_KEY])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            _unlock_schedule()


# 스케줄 한 바퀴. 다른 프로세스(스케줄러를 실수로 둘 띄웠거나, 스케줄을 포함한 run_jobs 와 함께 돈다)가
# 돌고 있으면 기다리지 않고 이번 주기를 건너뛴다. 겹치면 같은 질문의 답장 회수(Slack 조회와 판정 LLM 호출)가 중복된다.
# 건너뛰면 None, 돌았으면 새로 넣은 작업 목록을 돌려준다.
def run_schedule(now):
    with _schedule_lock() as acquired:
        if not acquired:
            logger.info('다른 프로세스가 스케줄링 중이라 이번 주기는 건너뜁니다')
            return None

        return _run_schedule(now)


# 독립 스케줄러(run_scheduler)의 루프. 큐 상태와 관계없이 주기마다 돈다.
# Worker 루프 안에서는 큐가 빌 때만 돌아서, 큐가 계속 차 있으면 멈춘 작업 정리와 주기 수집이 무기한 밀렸다.
# 한 바퀴가 실패해도 프로세스를 끝내지 않는다. 스케줄러가 멈추면 정리와 주기 수집이 모두 멈춘다.
def schedule_forever(every=None, stop=None):
    stop = stop or threading.Event()
    # 기본값을 여기서 읽는다. 인자 기본값으로 두면 정의 시점 값에 묶여 설정을 바꿔도 반영되지 않는다.
    # timedelta(0) 도 거짓이므로 `every or ...` 로 쓰면 안 된다.
    every = SCHEDULE_EVERY if every is None else every
    while not stop.is_set():
        try:
            run_schedule(timezone.now())
        except Exception:
            logger.exception('스케줄링 실패')
            # 연결이 끊긴 채면 다음 바퀴도 실패한다. 쓸 수 없는 연결은 닫아 다음 쿼리에서 새로 연다.
            close_old_connections()
        # 다음 주기는 일을 마친 시각부터 센다. 시작 시각으로 재면 한 바퀴가 주기를 넘길 때 쉬지 않고 돈다.
        stop.wait(every.total_seconds())


# schedule=False 면 Job 처리만 한다. Worker 를 여러 개 띄울 때는 모두 schedule=False 로 두고 스케줄은
# run_scheduler 하나가 맡는다. 기본값(스케줄 포함)은 Worker 하나로 운영하던 배포를 그대로 두기 위해서다.
def work_forever(idle_seconds=IDLE_SECONDS, stop_after_idle=None, schedule=True):
    idle_rounds = 0
    next_schedule = timezone.now()
    while True:
        if drain():
            idle_rounds = 0
            continue

        # 큐가 빈 김에 처리한다. 바쁠 때 끼어들지 않는다.
        if schedule and timezone.now() >= next_schedule:
            jobs = run_schedule(timezone.now())
            # 다음 주기는 일을 마친 시각부터 센다. 시작 시각으로 재면 스케줄링이 걸린
            # 시간만큼 대기가 줄고, 한 바퀴가 주기를 넘기는 순간 sleep 에 닿지 못한다.
            next_schedule = timezone.now() + SCHEDULE_EVERY
            if jobs:
                # 방금 넣은 작업을 다음 바퀴에서 바로 집는다.
                # 아무것도 넣지 않았으면 쉬어야 한다. 여기서 무조건 continue 하면
                # 큐가 빈 채로 루프만 도는 구간이 생긴다.
                idle_rounds = 0
                continue

        idle_rounds += 1
        if stop_after_idle is not None and idle_rounds >= stop_after_idle:
            return

        time.sleep(idle_seconds)
