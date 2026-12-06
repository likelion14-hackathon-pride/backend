import hashlib
from datetime import datetime, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from cards.generation import GENERATOR_VERSION, generate_cards
from handbook.drafting import draft_entries
from handbook.finalizing import finalize_entries
from handbook.models import HandbookEntry
from handbook.queries import live_entries

from .chunking import sync_chunks, untranslated_chunks
from .classifier import CLASSIFIER_VERSION, classify_documents
from .lease import LeaseLost, ensure_owned, owned, start, update_owned
from .models import Identity, IngestionJob, Item, RawDocument
from .slack import SlackClient, SlackError


# 확정됐는데 아직 검색되지 않거나 영어 제목이 없는 규칙.
# 확정 시점에 번역/임베딩을 걸지만 OpenAI가 죽어 있거나 Day 0 완료를 누르지 않으면 비어 있다.
# 그대로 두면 외국인 직원은 영어를 못 읽고 Ask SAI는 찾지 못한다.
def unfinished_entries(company):
    return list(
        live_entries(company).filter(
            Q(embedded_at__isnull=True) | Q(title_en__isnull=True),
            status=HandbookEntry.Status.CONFIRMED,
        )
    )


# 파이프라인 각 단계가 후보를 고르는 조건과 같아야 한다.
# 다르면 할 일이 없는데 작업을 돌리거나, 남았는데 건너뛴다.
def has_pending_work(company):
    documents = RawDocument.objects.filter(
        company=company,
        sync_state__in=[
            RawDocument.SyncState.CURRENT,
            RawDocument.SyncState.CHANGED,
        ],
    )

    if documents.filter(sync_state=RawDocument.SyncState.CHANGED).exists():
        return True

    if documents.exclude(classifier_version=CLASSIFIER_VERSION).exists():
        return True

    if live_entries(company).filter(
        Q(embedded_at__isnull=True) | Q(title_en__isnull=True),
        status=HandbookEntry.Status.CONFIRMED,
    ).exists():
        return True

    # 영어판이 없는 청크는 영어 질문에 걸리지 않는다. 수집이 끝난 뒤에도 남을 수 있어
    # 여기 넣지 않으면 밀린 번역이 영영 처리되지 않는다.
    if untranslated_chunks(company).exists():
        return True

    return (
        documents.filter(instruction_cards__isnull=True)
        .exclude(classified_as=RawDocument.ClassifiedAs.INSTRUCTION)
        .exclude(card_version=GENERATOR_VERSION)
        .exists()
    )


# 실수로 거대한 워크스페이스를 붙였을 때 요청이 무한정 길어지지 않게 하는 상한.
# 지금은 수집을 요청 안에서 동기로 처리하므로 반드시 필요하다.
MAX_MESSAGES_PER_CHANNEL = 1000

# 사람의 발언이 아닌 시스템 메시지. 규칙 추출에 쓸모가 없어 저장하지 않는다.
SKIPPED_SUBTYPES = {
    'channel_join',
    'channel_leave',
    'channel_topic',
    'channel_purpose',
    'channel_name',
    'channel_archive',
    'channel_unarchive',
}


def _occurred_at(ts):
    return datetime.fromtimestamp(float(ts), tz=dt_timezone.utc)


def _content_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


# https://<workspace>.slack.com/archives/<channel>/p<ts에서 점 제거>
def _permalink(workspace_url, channel_id, ts):
    if not workspace_url:
        return None

    return f'{workspace_url.rstrip("/")}/archives/{channel_id}/p{ts.replace(".", "")}'


def is_collectable(message):
    # 봇이 올린 메시지는 수집하지 않는다.
    # SAI가 보낸 확인 질문도 여기 걸린다. 안 막으면 자기가 쓴 글을 다시 읽고 규칙으로 만든다.
    # 슬랙은 앱 메시지에 bot_id 와 user 를 함께 실어 보내므로 bot_id 만으로 판단해야 한다.
    if message.get('bot_id'):
        return False
    if message.get('subtype') in SKIPPED_SUBTYPES:
        return False

    return bool((message.get('text') or '').strip())


_is_collectable = is_collectable


# 다른 회사 사용자와 이메일이 겹치면 남의 슬랙 계정에 연결될 수 있으므로 소속으로 먼저 거른다.
def _company_users_by_email(company_id):
    users = get_user_model().objects.filter(
        memberships__company_id=company_id,
        memberships__left_at__isnull=True,
    )

    return {user.email.lower(): user for user in users if user.email}


# 메시지마다 조회하지 않도록 수집 시작 시 한 번만 만든다.
# 이메일이 같은 SAI 계정이 있으면 함께 연결한다. 지시 카드의 담당자가 여기서 정해진다.
def build_identity_map(connection):
    members = SlackClient(connection.bot_token).users_list()
    users_by_email = _company_users_by_email(connection.company_id)

    identities = {}
    for member in members:
        if member.get('deleted'):
            continue

        profile = member.get('profile') or {}
        handle = profile.get('display_name') or profile.get('real_name') or member.get('name')
        defaults = {
            'company_id': connection.company_id,
            'external_handle': handle,
            'is_bot': bool(member.get('is_bot')),
            # 게스트가 아닌 정식 멤버를 내부인으로 본다.
            'is_internal': not member.get('is_restricted') and not member.get('is_ultra_restricted'),
        }

        matched = users_by_email.get((profile.get('email') or '').strip().lower())
        # 매칭에 실패했다고 기존 연결을 끊지는 않는다. 손으로 이어 둔 것을 지울 수 있다.
        if matched:
            defaults['user'] = matched

        identity, _ = Identity.objects.update_or_create(
            connection=connection,
            external_user_id=member['id'],
            defaults=defaults,
        )
        identities[member['id']] = identity

    return identities


# (item, external_ref) 유니크 제약 덕분에 같은 메시지를 다시 받아도 행이 늘지 않는다.
# 웹훅 재시도와 재수집 양쪽에서 이 성질에 기대고 있다.
def save_document(item, message, author_identity, workspace_url, thread_ref=None):
    text = message['text'].strip()
    external_ref = message['ts']

    _, is_created = RawDocument.objects.update_or_create(
        item=item,
        external_ref=external_ref,
        defaults={
            'company_id': item.company_id,
            'thread_ref': thread_ref,
            'author_identity': author_identity,
            'occurred_at': _occurred_at(external_ref),
            'permalink': _permalink(workspace_url, item.external_id, external_ref),
            'raw_text': text,
            'content_hash': _content_hash(text),
        },
    )

    return is_created


def _save_message(item, message, identity_map, workspace_url, thread_ref=None):
    return save_document(
        item, message, identity_map.get(message.get('user')), workspace_url, thread_ref
    )


def ingest_channel(item, identity_map, workspace_url, client):
    messages = client.channel_history(item.external_id, max_messages=MAX_MESSAGES_PER_CHANNEL)

    created = 0
    total = 0
    for message in messages:
        if _is_collectable(message):
            created += _save_message(item, message, identity_map, workspace_url)
            total += 1

        # 스레드 답글에 실제 논의가 담기는 경우가 많아 함께 가져온다.
        if not message.get('reply_count'):
            continue

        replies = client.thread_replies(item.external_id, message['ts'])
        for reply in replies:
            # 첫 항목은 부모 메시지라 중복이다.
            if reply['ts'] == message['ts'] or not _is_collectable(reply):
                continue
            created += _save_message(
                item, reply, identity_map, workspace_url, thread_ref=message['ts']
            )
            total += 1

    item.item_count = RawDocument.objects.filter(item=item).count()
    item.last_synced_at = timezone.now()
    item.save(update_fields=['item_count', 'last_synced_at'])

    return created, total


# 단계별 진행률. 수집이 끝났다고 100이 되면 화면의 진행바가 멈춘 것처럼 보인다.
# 실제로는 수집 뒤에 분류·임베딩·초안·카드가 남아 있고 그쪽이 더 오래 걸린다.
PROGRESS_COLLECTED = 30
PROGRESS_CLASSIFIED = 50
PROGRESS_EMBEDDED = 60
PROGRESS_DRAFTED = 80


# Job 상태 쓰기는 모두 소유권 조건부다(sources.lease). 소유권을 잃었으면 LeaseLost 로 멈춘다.
def _set_progress(job, value):
    update_owned(job, progress=value)


# 처리 단계를 모두 마친 원문을 처리 완료로 바꾼다. 회사 전체 원문이 대상이다.
def _mark_processed(company_id):
    RawDocument.objects.filter(
        company_id=company_id,
        sync_state=RawDocument.SyncState.CHANGED,
    ).update(sync_state=RawDocument.SyncState.CURRENT)


# 마무리 커밋. 처리 완료 표시(reset_changed)와 Job 완료 기록은 한 트랜잭션이라 함께 반영되거나 함께 빠진다.
# 정리된 뒤 깨어난 워커가 이 커밋을 하면 회사 전체의 CHANGED 원문을 처리 완료로 바꿔, 다음 작업이 처리할 몫을 지운다.
# 시작할 때 Job 행을 잠그며 주인인지 확인한다.
# - 스케줄러가 먼저 정리했으면 여기서 LeaseLost 로 멈춘다. 원문 행은 건드리지도 않는다.
# - 잠근 뒤에는 스케줄러의 정리가 이 행을 기다렸다가, 커밋 뒤 상태가 바뀐 것을 보고 건너뛴다.
#   모든 단계를 마친 작업이 마지막 순간에 실패로 바뀌지 않는다.
# 마지막 UPDATE 도 조건부라, 잠금이 없더라도 소유권을 잃었으면 트랜잭션째 롤백된다.
def _finish(job, errors, collection_failed=False, reset_changed=False):
    if collection_failed:
        status = IngestionJob.Status.FAILED
    elif errors:
        status = IngestionJob.Status.PARTIAL
    else:
        status = IngestionJob.Status.SUCCEEDED

    with transaction.atomic():
        if owned(job).select_for_update().values_list('id', flat=True).first() is None:
            raise LeaseLost(job.id)
        if reset_changed:
            _mark_processed(job.company_id)
        update_owned(
            job,
            status=status,
            progress=100,
            errors=errors or None,
            completed_at=timezone.now(),
            entry_count=job.entry_count,
        )

    return job


# 수집한 원문을 분류하고 검색용 벡터, 핸드북 초안, 지시 카드까지 만든다.
# Slack과 GitHub가 같은 처리 순서를 사용한다.
def process_documents(job, errors=None, collection_failed=False, draft_documents=None):
    errors = errors or []

    # 단계마다 시작 전에 아직 주인인지 확인한다. 소유권을 잃었으면 다음 단계의 LLM 호출과 쓰기를 하지 않는다.
    # 이미 진행 중인 단계의 쓰기는 막지 못한다. 그 구간은 기존 유니크 제약과 버전 표시(멱등 저장)에 기댄다.
    if draft_documents is not None:
        if not collection_failed:
            try:
                ensure_owned(job)
                entries, draft_errors = draft_entries(job.company, documents=draft_documents)
                errors += draft_errors
                job.entry_count = len(entries)
                _set_progress(job, PROGRESS_DRAFTED)
            except ImproperlyConfigured:
                errors.append({'scope': 'draft', 'code': 'openai_not_configured'})

        return _finish(job, errors, collection_failed)

    # 처리할 것이 없으면 AI 단계를 건너뛴다.
    # 초안 생성은 매번 규칙 문서 전체를 다시 부르므로, 주기 실행에서 그냥 두면 비용이 계속 나간다.
    if not collection_failed and not has_pending_work(job.company):
        return _finish(job, errors)

    # 뒷단계가 실패해도 앞단계 결과는 남긴다.
    if not collection_failed:
        try:
            ensure_owned(job)
            _, classify_errors = classify_documents(job.company_id)
            errors += classify_errors
            _set_progress(job, PROGRESS_CLASSIFIED)
            # 과거 사례 검색용 벡터. 말투 해석과 사례 기반 답변이 여기에 기댄다.
            ensure_owned(job)
            _, chunk_errors = sync_chunks(job.company)
            errors += chunk_errors
            # 확정 시점에 놓친 규칙을 여기서 거둔다. Day 0 답변이 대부분 여기 걸린다.
            ensure_owned(job)
            result = finalize_entries(unfinished_entries(job.company))
            errors += [{'scope': 'finalize', **error} for error in result['errors']]
            _set_progress(job, PROGRESS_EMBEDDED)
        except ImproperlyConfigured:
            errors.append({'scope': 'classify', 'code': 'openai_not_configured'})
        else:
            try:
                ensure_owned(job)
                entries, draft_errors = draft_entries(job.company)
                errors += draft_errors
                job.entry_count = len(entries)
                _set_progress(job, PROGRESS_DRAFTED)
                # 규칙과 별개로, 사람에게 내려온 지시는 카드로 만든다.
                ensure_owned(job)
                _, card_errors = generate_cards(job.company)
                errors += card_errors
            except ImproperlyConfigured:
                errors.append({'scope': 'draft', 'code': 'openai_not_configured'})

    return _finish(
        job, errors, collection_failed, reset_changed=not errors and not collection_failed
    )


# 수집 작업 실행. 워커가 큐에서 꺼내 호출한다.
def run_ingestion(job, connection):
    start(job)

    errors = []
    collection_failed = False

    # PROCESS 작업은 웹훅이 이미 받아 둔 원문만 처리한다. 슬랙을 다시 읽지 않는다.
    if job.kind == IngestionJob.Kind.COLLECT:
        items = list(
            Item.objects.filter(
                connection=connection, removed_at__isnull=True, id__in=job.item_ids
            ).order_by('id')
        )

        client = SlackClient(connection.bot_token)

        try:
            workspace_url = client.auth_test().get('url')
            identity_map = build_identity_map(connection)
        except SlackError as exc:
            return update_owned(
                job,
                status=IngestionJob.Status.FAILED,
                errors=[{'scope': 'workspace', 'code': exc.code}],
                completed_at=timezone.now(),
            )

        for index, item in enumerate(items, start=1):
            try:
                ingest_channel(item, identity_map, workspace_url, client)
            except SlackError as exc:
                errors.append({'itemId': item.id, 'label': item.label, 'code': exc.code})

            _set_progress(job, int(PROGRESS_COLLECTED * index / len(items)))

        collection_failed = bool(errors) and len(errors) == len(items)

    return process_documents(job, errors, collection_failed)
