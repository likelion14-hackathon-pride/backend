from django.db import migrations, models
from django.db.models import Count, F
from django.utils import timezone


# 인덱스를 만들기 전에 이미 쌓인 중복을 정리한다. 중복이 남아 있으면 인덱스 생성이 실패한다.
def merge_duplicate_jobs(apps, schema_editor):
    IngestionJob = apps.get_model('sources', 'IngestionJob')

    # 정리한 뒤 인덱스를 만들기 전에 Worker·요청이 중복을 다시 만들지 못하게 쓰기를 막는다.
    # 읽기는 막지 않는다. 잠금은 이 마이그레이션 트랜잭션이 끝날 때 풀린다.
    schema_editor.execute('LOCK TABLE sources_ingestionjob IN SHARE ROW EXCLUSIVE MODE')
    now = timezone.now()

    # 같은 (회사, 연결, 종류)의 대기 Job 은 가장 오래된 것에 item 을 합친다. 큐 순서를 지키려고 오래된 것을 남긴다.
    queued_keys = (
        IngestionJob.objects.filter(status='QUEUED', connection__isnull=False)
        .values('company_id', 'connection_id', 'kind')
        .annotate(count=Count('id'))
        .filter(count__gt=1)
    )
    for key in queued_keys:
        jobs = list(
            IngestionJob.objects.filter(
                status='QUEUED',
                company_id=key['company_id'],
                connection_id=key['connection_id'],
                kind=key['kind'],
            ).order_by('id')
        )
        keep, merged = jobs[0], jobs[1:]
        item_ids = set(keep.item_ids or [])
        for job in merged:
            item_ids.update(job.item_ids or [])
        keep.item_ids = sorted(item_ids)
        keep.save(update_fields=['item_ids'])
        IngestionJob.objects.filter(id__in=[job.id for job in merged]).update(
            status='FAILED',
            errors=[{'scope': 'worker', 'code': 'merged_duplicate'}],
            progress=100,
            completed_at=now,
        )

    # 같은 회사 RUNNING 이 여럿이면 가장 최근에 시작한 것만 살아 있는 Worker 의 Job 으로 본다.
    # 나머지는 reaper 가 정리했을 Job 과 같은 코드로 실패 처리한다.
    running_companies = (
        IngestionJob.objects.filter(status='RUNNING')
        .values('company_id')
        .annotate(count=Count('id'))
        .filter(count__gt=1)
    )
    for key in running_companies:
        jobs = list(
            IngestionJob.objects.filter(status='RUNNING', company_id=key['company_id'])
            .order_by(F('started_at').desc(nulls_last=True), '-id')
        )
        IngestionJob.objects.filter(id__in=[job.id for job in jobs[1:]]).update(
            status='FAILED',
            errors=[{'scope': 'worker', 'code': 'worker_died'}],
            progress=100,
            completed_at=now,
        )


class Migration(migrations.Migration):

    dependencies = [
        ('companies', '0002_remove_company_onboarding_completed_at'),
        ('sources', '0013_chunk_trigram_indexes'),
    ]

    operations = [
        migrations.RunPython(merge_duplicate_jobs, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='ingestionjob',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'RUNNING')), fields=('company',), name='uniq_running_job_per_company'),
        ),
        migrations.AddConstraint(
            model_name='ingestionjob',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'QUEUED')), fields=('company', 'connection', 'kind'), name='uniq_queued_job_per_connection_kind'),
        ),
    ]
