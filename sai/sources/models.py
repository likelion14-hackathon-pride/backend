from django.db import models
from django.contrib.postgres.indexes import GinIndex
from pgvector.django import VectorField, HnswIndex


class Connection(models.Model):
    class Kind(models.TextChoices):
        GITHUB = 'GITHUB'
        SLACK = 'SLACK'
        NOTION = 'NOTION'
        LOCAL = 'LOCAL'

    class Status(models.TextChoices):
        CONNECTED = 'CONNECTED'
        ERROR = 'ERROR'

    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='connections')
    kind = models.CharField(max_length=10, choices=Kind.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.CONNECTED)
    credential_ref = models.CharField(max_length=200, null=True, blank=True)
    external_workspace_id = models.CharField(max_length=32, null=True, blank=True, db_index=True)
    display_name = models.CharField(max_length=200, null=True, blank=True)
    # 원문 permalink를 조립하는 데 쓴다. 메시지마다 auth.test를 부르지 않으려고 저장해 둔다.
    workspace_url = models.CharField(max_length=200, null=True, blank=True)
    bot_token = models.CharField(max_length=200, null=True, blank=True)
    signing_secret = models.CharField(max_length=100, null=True, blank=True)
    github_app_id = models.CharField(max_length=32, null=True, blank=True)
    github_private_key = models.TextField(null=True, blank=True)
    github_webhook_secret = models.CharField(max_length=100, null=True, blank=True)
    # status가 ERROR일 때 원인. 채널 조회 실패 같은 건 연결을 막지 않고 여기에 남긴다.
    error_message = models.CharField(max_length=200, null=True, blank=True)
    disconnected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sources_connection'
        constraints = [
            # 회사당 소스 종류별로 살아 있는 연결은 하나.
            models.UniqueConstraint(
                fields=['company', 'kind'],
                condition=models.Q(disconnected_at__isnull=True),
                name='uniq_active_connection_per_kind',
            ),
            # 한 워크스페이스가 두 회사에 연결되면 웹훅이 어느 회사인지 정할 수 없다.
            models.UniqueConstraint(
                fields=['external_workspace_id'],
                condition=models.Q(disconnected_at__isnull=True),
                name='uniq_active_workspace',
            ),
        ]


# 외부 계정 <-> SAI 사용자 매핑
class Identity(models.Model):
    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='source_identities')
    connection = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name='identities')
    external_user_id = models.CharField(max_length=64)
    external_handle = models.CharField(max_length=120, null=True, blank=True)
    is_internal = models.BooleanField(default=False)
    is_bot = models.BooleanField(default=False)
    user = models.ForeignKey('accounts.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='source_identities')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sources_identity'
        constraints = [
            models.UniqueConstraint(fields=['connection', 'external_user_id'], name='uniq_identity_external_user'),
        ]


# 수집 대상 채널 / 업로드 파일
class Item(models.Model):
    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='source_items')
    connection = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name='items')
    external_id = models.CharField(max_length=200)
    label = models.CharField(max_length=200)
    scope = models.ForeignKey('handbook.CompanyScope', on_delete=models.SET_NULL, null=True, blank=True, related_name='source_items')
    is_scope_confirmed = models.BooleanField(default=False)
    item_count = models.IntegerField(default=0)
    storage_key = models.CharField(max_length=255, null=True, blank=True)
    mime_type = models.CharField(max_length=100, null=True, blank=True)
    byte_size = models.BigIntegerField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'sources_item'
        constraints = [
            models.UniqueConstraint(fields=['connection', 'external_id'], name='uniq_item_external_id'),
        ]


# 수집한 원문 1건
class RawDocument(models.Model):
    class ClassifiedAs(models.TextChoices):
        INSTRUCTION = 'INSTRUCTION'
        CONTEXT = 'CONTEXT'
        AMBIGUOUS = 'AMBIGUOUS'
        UNCLASSIFIED = 'UNCLASSIFIED'

    class SyncState(models.TextChoices):
        CURRENT = 'CURRENT'
        CHANGED = 'CHANGED'
        REMOVED = 'REMOVED'

    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='raw_documents')
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='documents')
    external_ref = models.CharField(max_length=200)
    thread_ref = models.CharField(max_length=200, null=True, blank=True)
    author_identity = models.ForeignKey(Identity, on_delete=models.SET_NULL, null=True, blank=True, related_name='documents')
    occurred_at = models.DateTimeField(null=True, blank=True)
    permalink = models.TextField(null=True, blank=True)
    raw_text = models.TextField()
    content_hash = models.CharField(max_length=64)
    classified_as = models.CharField(max_length=14, choices=ClassifiedAs.choices, default=ClassifiedAs.UNCLASSIFIED)
    classifier_version = models.CharField(max_length=20, null=True, blank=True)
    # 지시가 아니라고 판정된 문서에 남기는 표시.
    # 없으면 카드를 만들 때마다 과거 전체를 다시 판정하게 된다.
    card_version = models.CharField(max_length=20, null=True, blank=True)
    sync_state = models.CharField(max_length=10, choices=SyncState.choices, default=SyncState.CURRENT)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sources_rawdocument'
        constraints = [
            models.UniqueConstraint(fields=['item', 'external_ref'], name='uniq_document_external_ref'),
        ]


class Chunk(models.Model):
    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='chunks')
    document = models.ForeignKey(RawDocument, on_delete=models.CASCADE, related_name='chunks')
    scope = models.ForeignKey('handbook.CompanyScope', on_delete=models.PROTECT, null=True, blank=True, related_name='chunks')
    ord = models.SmallIntegerField(default=0)
    text = models.TextField()
    lang = models.CharField(max_length=2, default='ko')
    # 원문은 대부분 한국어인데 질문은 영어로 들어온다. 한쪽 벡터만 두면 교차언어 거리가
    # 컷오프에 걸려 사례가 통째로 버려진다. 규칙(HandbookEntry)과 같은 방식으로 양쪽을 둔다.
    text_en = models.TextField(null=True, blank=True)
    translated_at = models.DateTimeField(null=True, blank=True)
    embedding = VectorField(dimensions=1536, null=True, blank=True)
    embedding_en = VectorField(dimensions=1536, null=True, blank=True)
    embedding_model = models.CharField(max_length=40, null=True, blank=True)
    embedded_at = models.DateTimeField(null=True, blank=True)
    token_count = models.SmallIntegerField(default=0)
    is_secret_filtered = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sources_chunk'
        constraints = [
            # 재수집 때 같은 문서에 청크가 겹쳐 쌓이지 않게 한다.
            models.UniqueConstraint(fields=['document', 'ord'], name='uniq_chunk_document_ord'),
        ]
        indexes = [
            HnswIndex(
                name='chunk_emb_idx',
                fields=['embedding'],
                m=16,
                ef_construction=64,
                opclasses=['vector_cosine_ops'],
            ),
            HnswIndex(
                name='chunk_emb_en_idx',
                fields=['embedding_en'],
                m=16,
                ef_construction=64,
                opclasses=['vector_cosine_ops'],
            ),
            GinIndex(
                name='chunk_text_trgm_idx',
                fields=['text'],
                opclasses=['gin_trgm_ops'],
            ),
            GinIndex(
                name='chunk_text_en_trgm_idx',
                fields=['text_en'],
                opclasses=['gin_trgm_ops'],
            ),
        ]


class IngestionJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'QUEUED'
        RUNNING = 'RUNNING'
        SUCCEEDED = 'SUCCEEDED'
        PARTIAL = 'PARTIAL'
        FAILED = 'FAILED'

    # 웹훅으로 이미 받아 둔 원문은 슬랙에서 다시 가져올 필요가 없다.
    # 주기 실행이 매번 채널 전체를 다시 읽지 않도록 두 가지를 구분한다.
    class Kind(models.TextChoices):
        COLLECT = 'COLLECT'  # 슬랙에서 가져오고 처리한다
        PROCESS = 'PROCESS'  # 이미 있는 원문만 처리한다

    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='ingestion_jobs')
    # 한 작업은 한 연결만 다룬다(worker.run_job 의 mixed_source_connections).
    # 이게 없으면 깃헙 웹훅이 만든 작업이 슬랙 수집 주기까지 미룬다.
    connection = models.ForeignKey(Connection, on_delete=models.SET_NULL, null=True, blank=True, related_name='ingestion_jobs')
    kind = models.CharField(max_length=7, choices=Kind.choices, default=Kind.COLLECT)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    progress = models.SmallIntegerField(default=0)
    item_ids = models.JSONField(null=True, blank=True)
    entry_count = models.IntegerField(default=0)
    errors = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # 워커가 잡은 시각. 이게 없으면 죽은 워커가 남긴 RUNNING 을 구분할 수 없다.
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # 작업 소유권(sources.lease). 워커가 잡을 때 발급하고, 상태를 쓰는 모든 곳이 이 값을 조건으로 건다.
    # 소유권을 잃은 워커(스케줄러가 죽은 것으로 보고 정리한 뒤 다시 깨어난 워커)의 쓰기는 0행이 된다.
    lease_token = models.UUIDField(null=True, blank=True)
    # DB 시계 기준 만료 시각. 실행하는 동안 heartbeat 가 연장하고, 지나면 스케줄러가 정리한다.
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    # 잡은 워커(호스트:pid). 장애 분석용이다.
    claimed_by = models.CharField(max_length=100, null=True, blank=True)

    class Meta:
        db_table = 'sources_ingestionjob'
        constraints = [
            # 처리 단계는 회사 전체 원문을 대상으로 한다. 같은 회사 Job 두 개가 함께 돌면 같은 원문을
            # 두 번 분류하고, 같은 지시에 카드가 두 장 생긴다. 한 회사의 Job 은 하나씩만 실행한다.
            models.UniqueConstraint(
                fields=['company'],
                condition=models.Q(status='RUNNING'),
                name='uniq_running_job_per_company',
            ),
            # 같은 연결·종류의 대기 Job 은 하나로 합친다(queue.enqueue_job). 실행 중에 들어온 요청은
            # 이 대기 Job 에 쌓였다가 앞 Job 이 끝난 뒤 한 번에 처리된다.
            # COLLECT 와 PROCESS 는 하는 일이 달라서(슬랙을 다시 읽는지) 따로 하나씩 둔다.
            models.UniqueConstraint(
                fields=['company', 'connection', 'kind'],
                condition=models.Q(status='QUEUED'),
                name='uniq_queued_job_per_connection_kind',
            ),
        ]
        indexes = [
            # claim(worker.claim_job)은 대기 Job 중 가장 작은 id 를 고른다. 이 인덱스가 없으면 플래너가 PK 를
            # id 순으로 읽다가 처음 만나는 QUEUED 를 고르는데, 대기 Job 은 가장 최근 행이라 끝난 Job 이력을
            # 모두 지나야 만난다(이력에 비례). 대기 Job 만 담아 크기가 큐 길이에만 비례한다.
            models.Index(
                fields=['id'],
                condition=models.Q(status='QUEUED'),
                name='queued_job_claim_order',
            ),
        ]
