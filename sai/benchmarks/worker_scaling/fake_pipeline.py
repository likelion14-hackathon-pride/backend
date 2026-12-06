import json
import random
import threading
import time
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch


# 단계별 기준 지연(초). 실제 OpenAI 지연을 재현하려는 값이 아니라 줄인 값이다.
# 근거: benchmarks/README.md 모델 파일럿 실측에서 저비용 구성은 논리 호출 17회에 49,217ms, 호출당 약 2.9초였다.
# 실제 PROCESS Job 하나는 분류·임베딩·초안·카드로 호출이 4번 이상이라 10초를 넘는다.
# 측정 한 번을 몇 분 안에 끝내려고 Job 하나를 약 2초로 줄였다. 단계 사이 비율은 LLM 호출이 무거운
# 분류·초안을 길게 잡은 임의 값이다. 지연을 줄일수록 DB 오버헤드 비중이 커져 확장 효율은 보수적으로 나온다.
DEFAULT_STAGE_SECONDS = {
    'classify': 0.6,
    'chunks': 0.4,
    'finalize': 0.1,
    'draft': 0.6,
    'cards': 0.3,
}
STAGES = tuple(DEFAULT_STAGE_SECONDS)
INJECTED_ERROR = 'bench_injected_error'

# COLLECT Job 의 수집 단계(Slack 채널·GitHub 레포 다시 읽기) 기준 지연(초). W2 에서만 쓰인다.
# 다시 읽어도 새 원문은 만들지 않는다. 같은 채널을 또 읽으면 실제로도 바뀐 것이 없다.
DEFAULT_COLLECT_SECONDS = 0.3
COLLECT_STAGE = 'collect'

# 스케줄러 프로세스가 남기는 기록의 worker 값
SCHEDULER = 'scheduler'


# 지연과 오류는 (seed, 회사, 단계)로만 정한다. 어느 Worker 가 집든, Worker 를 몇 개 띄우든 같은 작업량이 된다.
# random.Random 에 문자열 seed 를 주면 PYTHONHASHSEED 와 무관하게 프로세스마다 같은 값이 나온다.
def stage_delay(seed, company_key, stage, base_seconds, weight=1.0, jitter=0.2):
    rng = random.Random(f'{seed}:{company_key}:{stage}:delay')

    return base_seconds * weight * rng.uniform(1 - jitter, 1 + jitter)


def stage_fails(seed, company_key, stage, error_rate):
    if error_rate <= 0:
        return False
    rng = random.Random(f'{seed}:{company_key}:{stage}:error')

    return rng.random() < error_rate


class EventLog:
    def __init__(self, path):
        self._file = open(path, 'a', encoding='utf-8')
        # heartbeat 스레드도 기록한다. 줄이 섞이지 않게 한 번에 한 스레드만 쓴다.
        self._lock = threading.Lock()

    # Worker 가 강제 종료돼도 그때까지의 기록은 남도록 매번 flush 한다. 이벤트는 Job 당 열 줄 남짓이다.
    def write(self, event):
        line = json.dumps(event, ensure_ascii=False) + '\n'
        with self._lock:
            self._file.write(line)
            self._file.flush()

    def close(self):
        self._file.close()


class MemoryLog:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


class _FakeSlackClient:
    def __init__(self, token):
        self.token = token

    def auth_test(self):
        return {'url': 'https://bench.slack.com/'}


# sources.ingestion 이 import 해 둔 AI 단계 5개와 Slack·GitHub 수집 함수만 바꾼다. 반환 형태는 실제 함수와
# 같고, 오류는 실제 단계처럼 errors 목록으로 돌려줘 Job 이 PARTIAL 이 되게 한다.
class FakePipeline:
    def __init__(self, config, worker_id, log):
        self.stage_seconds = config['stage_seconds']
        self.collect_seconds = config.get('collect_seconds', DEFAULT_COLLECT_SECONDS)
        self.jitter = config['jitter']
        self.error_rate = config['error_rate']
        self.seed = config['seed']
        self.companies = config['companies']
        self.worker_id = worker_id
        self.log = log
        self.job = None

    def _stage(self, stage, documents=None):
        job = self.job
        company = self.companies.get(
            str(job.company_id), {'key': str(job.company_id), 'weight': 1.0}
        )
        base = self.collect_seconds if stage == COLLECT_STAGE else self.stage_seconds[stage]
        delay = stage_delay(self.seed, company['key'], stage, base, company['weight'], self.jitter)
        failed = stage_fails(self.seed, company['key'], stage, self.error_rate)

        start = time.time()
        time.sleep(delay)
        end = time.time()
        event = {
            'type': 'stage',
            'worker': self.worker_id,
            'job': job.id,
            'company': job.company_id,
            'stage': stage,
            'start': start,
            'end': end,
            'failed': failed,
        }
        if documents is not None:
            event['documents'] = documents
        self.log.write(event)

        return [{'scope': stage, 'code': INJECTED_ERROR}] if failed else []

    def classify_documents(self, company_id, documents=None):
        from sources.classifier import CLASSIFIER_VERSION
        from sources.models import RawDocument

        # 실제 분류처럼 시작할 때 미분류 원문을 읽어 오고, 끝나면 그 원문에 버전을 남긴다.
        # 같은 회사 Job 이 뒤에 다시 오면 has_pending_work 가 할 일이 없다고 보고 AI 단계를 건너뛴다.
        # 같은 회사 Job 두 개가 겹쳐 돌면 둘 다 같은 원문을 읽는다. 기록한 id 로 중복 처리를 센다.
        pending = list(
            RawDocument.objects.filter(company_id=company_id)
            .exclude(classifier_version=CLASSIFIER_VERSION)
            .order_by('id')
            .values_list('id', flat=True)
        )
        errors = self._stage('classify', documents=pending)
        if not errors and pending:
            RawDocument.objects.filter(id__in=pending).update(classifier_version=CLASSIFIER_VERSION)

        return [], errors

    def ingest_channel(self, item, identity_map, workspace_url, client):
        self._stage(COLLECT_STAGE)

    def ingest_repository(self, item, client):
        self._stage(COLLECT_STAGE)

    def sync_chunks(self, company):
        return [], self._stage('chunks')

    def finalize_entries(self, entries):
        return {'translated': 0, 'embedded': 0, 'errors': self._stage('finalize')}

    def draft_entries(self, company, documents=None):
        return [], self._stage('draft')

    def generate_cards(self, company, documents=None):
        from cards.generation import GENERATOR_VERSION
        from sources.models import RawDocument

        # 실제 카드 단계는 지시가 아니라고 판정한 원문에 판정 버전을 남긴다. 남기지 않으면 has_pending_work 가
        # 계속 참이라서, 같은 회사의 뒤 Job 이 할 일이 없어도 AI 단계를 모두 다시 돈다.
        pending = list(
            RawDocument.objects.filter(
                company=company,
                sync_state__in=[RawDocument.SyncState.CURRENT, RawDocument.SyncState.CHANGED],
                instruction_cards__isnull=True,
            )
            .exclude(classified_as=RawDocument.ClassifiedAs.INSTRUCTION)
            .exclude(card_version=GENERATOR_VERSION)
            .values_list('id', flat=True)
        )
        errors = self._stage('cards')
        if not errors and pending:
            RawDocument.objects.filter(id__in=pending).update(card_version=GENERATOR_VERSION)

        return [], errors

    def patches(self):
        return [
            patch('sources.ingestion.classify_documents', self.classify_documents),
            patch('sources.ingestion.sync_chunks', self.sync_chunks),
            patch('sources.ingestion.finalize_entries', self.finalize_entries),
            patch('sources.ingestion.draft_entries', self.draft_entries),
            patch('sources.ingestion.generate_cards', self.generate_cards),
            patch('sources.ingestion.SlackClient', _FakeSlackClient),
            patch('sources.ingestion.build_identity_map', lambda connection: {}),
            patch('sources.ingestion.ingest_channel', self.ingest_channel),
            patch('sources.github_ingestion.github_client', lambda connection: None),
            patch('sources.github_ingestion.ingest_repository', self.ingest_repository),
        ]


# run_job 을 감싸 Job 단위 시작·종료와 처리한 Worker 를 남긴다. 지금 Job 행에는 어느 Worker 가
# 집었는지 남지 않으므로 Worker 별 처리 수는 이 기록으로 센다.
# 시작 기록은 W3 가 장애를 넣을 Worker 를 찾는 데 쓴다.
def recording_run_job(original, pipeline, log, worker_id):
    def run_job(job):
        pipeline.job = job
        result = None
        start = time.time()
        log.write({
            'type': 'job_start',
            'worker': worker_id,
            'job': job.id,
            'company': job.company_id,
            'start': start,
        })
        try:
            result = original(job)
            return result
        finally:
            end = time.time()
            pipeline.job = None
            log.write({
                'type': 'job',
                'worker': worker_id,
                'job': job.id,
                'company': job.company_id,
                'start': start,
                'end': end,
                'status': getattr(result, 'status', None),
            })

    return run_job


# reaper 가 Job 을 실패로 정리한 시각을 남긴다. 원래 Worker 가 나중에 상태를 덮어쓰면 Job 행에는 흔적이 남지 않는다.
def recording_reap(original, log, worker_id):
    def reap(job, dead):
        reaped = original(job, dead)
        if reaped:
            log.write({
                'type': 'reap',
                'worker': worker_id,
                'job': job.id,
                'company': job.company_id,
                'time': time.time(),
            })

        return reaped

    return reap


# heartbeat 한 번(lease 연장)의 시각과 결과. 죽은 Worker 의 lease 가 언제 만료됐는지 이 기록으로 계산한다.
def recording_renew(original, log, worker_id):
    def renew(job):
        renewed = original(job)
        log.write({
            'type': 'heartbeat',
            'worker': worker_id,
            'job': job.id,
            'time': time.time(),
            'renewed': renewed,
        })

        return renewed

    return renew


# 소유권을 잃어 멈춘 Job (fencing 으로 막힌 쓰기).
def recording_lease_lost(original, log, worker_id):
    def lease_lost(job):
        original(job)
        log.write({
            'type': 'fenced',
            'worker': worker_id,
            'job': job.id,
            'company': job.company_id,
            'time': time.time(),
        })

    return lease_lost


# 스케줄러 중 reaper 만 남긴다. 나머지(완료 Task 삭제, Slack 답장 회수, 주기 작업 생성)는 외부 API 를 부르거나
# 측정과 무관한 Job 을 만든다.
def reaper_only_schedule(now):
    from sources import worker

    worker.reap_stale_jobs(now)

    return []


# Worker 는 AI 단계, 수집, run_job·heartbeat·fencing 기록만 바꾸고 나머지는 실제 코드(run_jobs --no-schedule)를
# 그대로 돈다. 주기 작업은 Worker 가 아니라 별도 스케줄러 프로세스가 맡는다 (patched_scheduler).
# lease 는 (LEASE 초, HEARTBEAT 초)다. W3 에서 줄인다. 실제 기본값은 120초, 30초다.
def patched_worker(pipeline, log, worker_id, lease=None):
    from django.test import override_settings

    from sources import lease as lease_module
    from sources import worker

    stack = ExitStack()
    for patcher in pipeline.patches():
        stack.enter_context(patcher)
    stack.enter_context(patch.object(
        worker, 'run_job', recording_run_job(worker.run_job, pipeline, log, worker_id)
    ))
    stack.enter_context(patch.object(
        worker, '_lease_lost', recording_lease_lost(worker._lease_lost, log, worker_id)
    ))
    stack.enter_context(patch.object(
        lease_module, 'renew', recording_renew(lease_module.renew, log, worker_id)
    ))
    if lease is not None:
        lease_seconds, heartbeat_seconds = lease
        stack.enter_context(override_settings(
            JOB_LEASE_SECONDS=lease_seconds, JOB_HEARTBEAT_SECONDS=heartbeat_seconds
        ))

    return stack


# W3 의 스케줄러 프로세스. reaper 만 켜고, (STALE 초, 스케줄 주기 초)로 두 시간을 줄인다.
# 실제 기본값은 STALE_AFTER 30분, SCHEDULE_EVERY 60초다. 정리한 Job 은 'scheduler' 이름으로 기록한다.
# lease 가 있는 Job 은 STALE 이 아니라 Job 행의 lease 만료 시각으로 정리한다. 그 시간은 Worker 쪽 설정이 정한다.
def patched_scheduler(log, reaper):
    from sources import worker

    stale_seconds, schedule_seconds = reaper
    stack = ExitStack()
    stack.enter_context(patch.object(worker, 'STALE_AFTER', timedelta(seconds=stale_seconds)))
    stack.enter_context(patch.object(worker, 'SCHEDULE_EVERY', timedelta(seconds=schedule_seconds)))
    stack.enter_context(patch.object(worker, '_reap', recording_reap(worker._reap, log, SCHEDULER)))
    stack.enter_context(patch.object(worker, '_run_schedule', reaper_only_schedule))

    return stack
