"""수집 작업 소유권(lease).

워커가 작업을 잡으면 token 을 받는다. 그 작업의 상태는 token 을 가진 워커만 쓸 수 있다.

- 발급: claim 트랜잭션에서 token 과 만료 시각을 저장한다 (worker.claim_job → grant)
- 연장: 실행하는 동안 LeaseKeeper 스레드가 HEARTBEAT 마다 만료 시각을 미룬다
- 회수: 만료 시각이 지난 RUNNING 작업은 스케줄러가 실패로 정리한다 (worker.reap_stale_jobs)
- 차단(fencing): 진행률·실패·마무리 기록은 모두 "id 와 token 이 같고 RUNNING 인 행"에 대한 조건부 UPDATE 다.
  정리된 뒤 다시 깨어난 워커의 쓰기는 0행이 되고 LeaseLost 로 멈춘다.

만료 시각은 DB 시계(now())로 계산하고 비교한다. 워커가 여러 서버에 있어도 서버 시계 차이로 오판하지 않는다.
"""
import logging
import os
import socket
import threading
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, connection
from django.db.models.functions import Now
from django.utils import timezone

from .models import IngestionJob

logger = logging.getLogger(__name__)

# 작업이 끝난 뒤 heartbeat 스레드를 기다리는 최대 시간. 연장 UPDATE 가 행 잠금을 잠깐 기다리는 정도면 충분하다.
# 넘겨도 데몬 스레드라 프로세스를 붙잡지 않고, 늦게 연장하더라도 끝난 작업이라 0행이다.
STOP_TIMEOUT_SECONDS = 10


class LeaseLost(Exception):
    def __init__(self, job_id):
        super().__init__(f'작업 소유권을 잃었습니다 job={job_id}')
        self.job_id = job_id


# 설정은 부를 때마다 읽는다. 측정 하니스가 프로세스 안에서 값을 줄인다.
def _expiry():
    return Now() + timedelta(seconds=settings.JOB_LEASE_SECONDS)


def worker_name():
    return f'{socket.gethostname()[:80]}:{os.getpid()}'


# claim 트랜잭션 안에서 부른다. 저장할 필드 이름을 돌려준다.
def grant(job):
    job.lease_token = uuid.uuid4()
    job.lease_expires_at = _expiry()
    job.claimed_by = worker_name()

    return ['lease_token', 'lease_expires_at', 'claimed_by']


# 지금 이 작업의 주인인가. token 이 None 이면 lease_token IS NULL 로 바뀐다.
# claim 을 거치지 않고 runner 를 바로 부른 경우(테스트)에도 예전처럼 쓸 수 있다.
def owned(job):
    return IngestionJob.objects.filter(
        id=job.id, lease_token=job.lease_token, status=IngestionJob.Status.RUNNING
    )


def ensure_owned(job):
    if not owned(job).exists():
        raise LeaseLost(job.id)


# 주인일 때만 쓴다. 0행이면 스케줄러가 이미 정리했다는 뜻이라 아무것도 쓰지 않고 멈춘다.
def update_owned(job, **fields):
    if not owned(job).update(**fields):
        raise LeaseLost(job.id)
    for name, value in fields.items():
        setattr(job, name, value)

    return job


# runner 시작. 워커는 claim 에서 이미 RUNNING 으로 바꿨으므로 주인인지만 확인한다.
# 여기서 다시 RUNNING 을 저장하면, 그 사이 정리된 작업을 되살린다.
# claim 을 거치지 않고 runner 를 바로 부르면(테스트) 예전처럼 여기서 RUNNING 으로 바꾼다.
def start(job):
    if job.lease_token is None:
        job.status = IngestionJob.Status.RUNNING
        job.started_at = job.started_at or timezone.now()
        job.save(update_fields=['status', 'started_at'])
        return job

    ensure_owned(job)

    return job


# heartbeat 한 번. 연장했으면 True, 주인이 아니면(스케줄러가 정리함) False.
# 스케줄러의 정리와 동시에 실행돼도 PostgreSQL 이 행 잠금을 잡은 뒤 조건을 다시 평가하므로 둘 중 하나만 반영된다.
def renew(job):
    return bool(owned(job).update(lease_expires_at=_expiry()))


class LeaseKeeper:
    """작업을 실행하는 동안 다른 스레드에서 lease 를 연장한다.

    메인 스레드가 LLM 응답을 기다리는 동안에도 연장돼야 해서 스레드로 둔다. 진행 지점마다 연장하면
    한 단계(LLM 호출 여러 번)가 길 때 끊긴다.
    Django 는 스레드마다 DB 연결을 따로 연다. 이 스레드는 자기 연결을 쓰고 끝날 때 닫는다.
    데몬 스레드라 프로세스가 죽으면 함께 멈추고, 그러면 연장이 끊겨 lease 가 만료된다.
    """

    def __init__(self, job):
        self.job = job
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        # claim 을 거치지 않은 작업은 lease 가 없어 연장할 것도 없다.
        if self.job.lease_token is not None:
            self._thread = threading.Thread(
                target=self._run, name=f'lease-{self.job.id}', daemon=True
            )
            self._thread.start()

        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(STOP_TIMEOUT_SECONDS)
            if self._thread.is_alive():
                logger.warning('lease 연장 스레드가 끝나지 않았습니다 job=%s', self.job.id)

        return False

    def _run(self):
        started = time.monotonic()
        try:
            while not self._stop.wait(settings.JOB_HEARTBEAT_SECONDS):
                # heartbeat 는 프로세스가 살아 있다는 것만 알려 준다. 어딘가에 매달린 작업이 회사의
                # 다음 작업을 영원히 막지 않도록, 최대 실행 시간이 지나면 연장을 멈춰 만료되게 한다.
                if time.monotonic() - started > settings.JOB_MAX_RUNTIME_SECONDS:
                    logger.warning('최대 실행 시간을 넘겨 lease 연장을 멈춥니다 job=%s', self.job.id)
                    return
                try:
                    renewed = renew(self.job)
                except DatabaseError:
                    # 일시적인 DB 오류는 다음 주기에 다시 시도한다. LEASE 안에 한 번만 성공하면 된다.
                    logger.exception('lease 연장 실패 job=%s', self.job.id)
                    connection.close()
                    continue
                if renewed:
                    continue
                # 0행은 스케줄러가 정리했거나, 메인 스레드가 방금 작업을 마무리했다는 뜻이다(이제 RUNNING 이 아니다).
                # 둘을 여기서는 구분하지 않는다. 쓰기를 막는 것은 메인 스레드의 조건부 UPDATE 이고 경고도 거기서 남긴다.
                if not self._stop.is_set():
                    self.lost.set()
                    logger.info('lease 를 연장하지 못해 heartbeat 를 멈춥니다 job=%s', self.job.id)
                return
        finally:
            connection.close()
