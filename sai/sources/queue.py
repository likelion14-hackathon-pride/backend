from django.db import IntegrityError, transaction

from .models import IngestionJob

QUEUED_CONSTRAINT = 'uniq_queued_job_per_connection_kind'
RUNNING_CONSTRAINT = 'uniq_running_job_per_company'

# 합칠 대기 Job 이 없어 만들려는데 다른 요청이 먼저 만들었고, 다시 합치려는 사이 Worker 가 그 Job 을 가져가면
# 처음부터 다시 한다. 한 바퀴마다 Worker 가 대기 Job 을 하나씩 가져가야 하므로 실제로는 두세 번 안에 끝난다.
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
            # 대기 Job 이 아예 없거나, 잠그기 직전에 Worker 가 가져가 RUNNING 이 됐다. 이미 시작한 Job 에
            # 끼우면 이번 요청이 빠질 수 있으니 새 대기 Job 을 만든다.
            return None

        merged = sorted(set(job.item_ids or []) | set(item_ids))
        if merged != job.item_ids:
            job.item_ids = merged
            job.save(update_fields=['item_ids'])

    return job


# Job 을 만드는 모든 경로(스케줄러, GitHub 웹훅, 수집·업로드 API)가 이 함수를 쓴다.
# 같은 (회사, 연결, 종류)의 대기 Job 이 있으면 새로 만들지 않고 그 Job 에 item 을 합친다.
#
# 요청이 몰릴 때는 대기 Job 이 이미 있는 경우가 대부분이라 먼저 합쳐 본다. 먼저 만들어 보면 대부분의 요청이
# 실패한 INSERT 와 롤백을 한 번씩 치른다 (W2 측정에서 요청 840회에 롤백 약 800회).
#
# 합칠 대기 Job 이 없으면 만든다. 요청 둘이 동시에 "없음"을 보고 둘 다 만들려 해도 부분 유니크 인덱스
# (uniq_queued_job_per_connection_kind)가 하나만 남긴다. 같은 키를 아직 커밋하지 않은 트랜잭션이 있으면 INSERT 는
# 그 트랜잭션이 끝날 때까지 기다렸다가 실패한다. 진 쪽은 처음으로 돌아가 방금 생긴 대기 Job 에 합친다.
def enqueue_job(company, connection, kind, item_ids):
    item_ids = sorted(set(item_ids))
    for _ in range(ENQUEUE_ATTEMPTS):
        job = _merge_into_queued(company, connection, kind, item_ids)
        if job is not None:
            return job

        try:
            # savepoint. 요청이 바깥 트랜잭션 안에 있어도 실패한 INSERT 만 되돌리고 이어서 병합한다.
            with transaction.atomic():
                return IngestionJob.objects.create(
                    company=company, connection=connection, kind=kind, item_ids=item_ids
                )
        except IntegrityError as error:
            if violated_constraint(error) != QUEUED_CONSTRAINT:
                raise

    raise EnqueueConflict(
        f'대기 Job 을 만들거나 합치지 못했습니다 company={getattr(company, "id", company)} '
        f'connection={getattr(connection, "id", connection)} kind={kind}'
    )
