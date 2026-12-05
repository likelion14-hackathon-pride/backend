from django.db import IntegrityError, transaction

from .models import IngestionJob

QUEUED_CONSTRAINT = 'uniq_queued_job_per_connection_kind'
RUNNING_CONSTRAINT = 'uniq_running_job_per_company'

# 병합하려던 대기 Job 을 그사이 Worker 가 가져가면 처음부터 다시 한다. 다시 할 때마다 Worker 가
# 대기 Job 을 하나씩 가져가야 하므로 실제로는 두 번 안에 끝난다.
ENQUEUE_ATTEMPTS = 5


class EnqueueConflict(RuntimeError):
    pass


# 어느 제약을 어겼는지. 다른 무결성 오류(FK 등)까지 병합·재시도로 삼키지 않으려고 이름으로 가린다.
def violated_constraint(error):
    return getattr(getattr(error.__cause__, 'diag', None), 'constraint_name', None)


def _merge_into_queued(company, connection, kind, item_ids):
    with transaction.atomic():
        # 잠근 동안 Worker 는 이 Job 을 건너뛴다(SKIP LOCKED). 병합이 끝난 뒤 가져가면 합친 item 까지 처리한다.
        job = (
            IngestionJob.objects.select_for_update()
            .filter(
                company=company,
                connection=connection,
                kind=kind,
                status=IngestionJob.Status.QUEUED,
            )
            .first()
        )
        if job is None:
            # INSERT 가 실패한 뒤 잠그기 전에 Worker 가 가져갔다. 이미 시작한 Job 에 끼우면
            # 이번 요청이 빠질 수 있으니 새 대기 Job 을 만든다.
            return None

        merged = sorted(set(job.item_ids or []) | set(item_ids))
        if merged != job.item_ids:
            job.item_ids = merged
            job.save(update_fields=['item_ids'])

    return job


# Job 을 만드는 모든 경로(스케줄러, GitHub 웹훅, 수집·업로드 API)가 이 함수를 쓴다.
# 같은 (회사, 연결, 종류)의 대기 Job 이 있으면 새로 만들지 않고 그 Job 에 item 을 합친다.
#
# 먼저 조회하고 없으면 만드는 방식은 요청 둘이 동시에 "없음"을 보고 둘 다 만든다. 그래서 먼저 만들어 보고
# 부분 유니크 인덱스(uniq_queued_job_per_connection_kind)가 막으면 병합한다. 같은 키를 아직 커밋하지 않은
# 트랜잭션이 있으면 INSERT 는 그 트랜잭션이 끝날 때까지 기다렸다가 실패하므로, 동시에 와도 하나만 만들어진다.
def enqueue_job(company, connection, kind, item_ids):
    item_ids = sorted(set(item_ids))
    for _ in range(ENQUEUE_ATTEMPTS):
        try:
            # savepoint. 요청이 바깥 트랜잭션 안에 있어도 실패한 INSERT 만 되돌리고 이어서 병합한다.
            with transaction.atomic():
                return IngestionJob.objects.create(
                    company=company, connection=connection, kind=kind, item_ids=item_ids
                )
        except IntegrityError as error:
            if violated_constraint(error) != QUEUED_CONSTRAINT:
                raise

        job = _merge_into_queued(company, connection, kind, item_ids)
        if job is not None:
            return job

    raise EnqueueConflict(
        f'대기 Job 을 만들거나 합치지 못했습니다 company={getattr(company, "id", company)} '
        f'connection={getattr(connection, "id", connection)} kind={kind}'
    )
