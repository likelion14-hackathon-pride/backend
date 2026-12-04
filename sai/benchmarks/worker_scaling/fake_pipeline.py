import json
import random
import time
from contextlib import ExitStack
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

    # Worker 가 강제 종료돼도 그때까지의 기록은 남도록 매번 flush 한다. 이벤트는 Job 당 6줄뿐이다.
    def write(self, event):
        self._file.write(json.dumps(event, ensure_ascii=False) + '\n')
        self._file.flush()

    def close(self):
        self._file.close()


class MemoryLog:
    def __init__(self):
        self.events = []

    def write(self, event):
        self.events.append(event)


# sources.ingestion 이 import 해 둔 AI 단계 5개만 바꾼다. 반환 형태는 실제 함수와 같고,
# 오류는 실제 단계처럼 errors 목록으로 돌려줘 Job 이 PARTIAL 이 되게 한다.
class FakePipeline:
    def __init__(self, config, worker_id, log):
        self.stage_seconds = config['stage_seconds']
        self.jitter = config['jitter']
        self.error_rate = config['error_rate']
        self.seed = config['seed']
        self.companies = config['companies']
        self.worker_id = worker_id
        self.log = log
        self.job = None

    def _stage(self, stage):
        job = self.job
        company = self.companies.get(
            str(job.company_id), {'key': str(job.company_id), 'weight': 1.0}
        )
        delay = stage_delay(
            self.seed, company['key'], stage, self.stage_seconds[stage],
            company['weight'], self.jitter,
        )
        failed = stage_fails(self.seed, company['key'], stage, self.error_rate)

        start = time.time()
        time.sleep(delay)
        end = time.time()
        self.log.write({
            'type': 'stage',
            'worker': self.worker_id,
            'job': job.id,
            'company': job.company_id,
            'stage': stage,
            'start': start,
            'end': end,
            'failed': failed,
        })

        return [{'scope': stage, 'code': INJECTED_ERROR}] if failed else []

    def classify_documents(self, company_id, documents=None):
        from sources.classifier import CLASSIFIER_VERSION
        from sources.models import RawDocument

        errors = self._stage('classify')
        if not errors:
            # 실제 분류처럼 처리한 원문에 버전을 남긴다. 같은 회사 Job 이 뒤에 다시 오면
            # has_pending_work 가 할 일이 없다고 보고 AI 단계를 건너뛰는 실제 동작이 그대로 나온다.
            RawDocument.objects.filter(company_id=company_id).exclude(
                classifier_version=CLASSIFIER_VERSION
            ).update(classifier_version=CLASSIFIER_VERSION)

        return [], errors

    def sync_chunks(self, company):
        return [], self._stage('chunks')

    def finalize_entries(self, entries):
        return {'translated': 0, 'embedded': 0, 'errors': self._stage('finalize')}

    def draft_entries(self, company, documents=None):
        return [], self._stage('draft')

    def generate_cards(self, company, documents=None):
        return [], self._stage('cards')

    def patches(self):
        return [
            patch('sources.ingestion.classify_documents', self.classify_documents),
            patch('sources.ingestion.sync_chunks', self.sync_chunks),
            patch('sources.ingestion.finalize_entries', self.finalize_entries),
            patch('sources.ingestion.draft_entries', self.draft_entries),
            patch('sources.ingestion.generate_cards', self.generate_cards),
        ]


# run_job 을 감싸 Job 단위 시작·종료와 처리한 Worker 를 남긴다. 지금 Job 행에는 어느 Worker 가
# 집었는지 남지 않으므로 Worker 별 처리 수는 이 기록으로 센다.
def recording_run_job(original, pipeline, log, worker_id):
    def run_job(job):
        pipeline.job = job
        result = None
        start = time.time()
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


# Worker 루프는 실제 코드 그대로 두고 AI 단계, run_job 기록, 스케줄러만 바꾼다.
# 스케줄러는 Slack 답장 회수와 주기 작업 생성을 부르는데, 측정 대상이 아니고 외부 API 를 부르므로 끈다.
def patched_worker(pipeline, log, worker_id):
    from sources import worker

    stack = ExitStack()
    for patcher in pipeline.patches():
        stack.enter_context(patcher)
    stack.enter_context(patch.object(
        worker, 'run_job', recording_run_job(worker.run_job, pipeline, log, worker_id)
    ))
    stack.enter_context(patch.object(worker, '_run_schedule', lambda now: []))

    return stack
