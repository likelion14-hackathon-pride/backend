import django.contrib.postgres.operations
from django.db import migrations, models


# Job 이력은 지우지 않아 계속 쌓인다. 일반 CREATE INDEX 는 만드는 동안 표의 INSERT·UPDATE 를 막아
# 그동안 enqueue·claim·heartbeat 가 멈춘다. CONCURRENTLY 는 쓰기를 막지 않는 대신 트랜잭션 안에서 돌 수
# 없어 atomic = False 로 둔다. 도중에 실패하면 INVALID 인덱스가 남으므로 DROP INDEX 후 다시 적용한다.
class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('sources', '0015_ingestionjob_lease'),
    ]

    operations = [
        django.contrib.postgres.operations.AddIndexConcurrently(
            model_name='ingestionjob',
            index=models.Index(
                condition=models.Q(status='QUEUED'),
                fields=['id'],
                name='queued_job_claim_order',
            ),
        ),
    ]
