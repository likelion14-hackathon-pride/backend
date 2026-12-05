import hashlib
import threading
import time


# 요청 경로. 수집 API 는 Slack·GitHub 연결을 골라 보낼 수 있고, GitHub 는 웹훅으로도 Job 이 생긴다.
# 순서대로 돌려 쓰므로 회사마다 Slack 절반, GitHub API 1/4, GitHub 웹훅 1/4 이 된다.
BURST_PATHS = ('api_slack', 'api_github', 'api_slack', 'webhook_github')
PERIODIC_PATHS = ('webhook_github', 'api_slack')

START_TIMEOUT_SECONDS = 30


def _post_collect(owner, company_id, provider):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from sources.views import IngestionJobListCreateView

    # 미들웨어를 거치지 않고 실제 뷰를 부른다. 요청 검증, 연결·Item 조회, Job 생성은 운영과 같은 코드다.
    request = APIRequestFactory().post(
        f'/api/companies/{company_id}/ingestion-jobs', {'provider': provider}, format='json'
    )
    force_authenticate(request, user=owner)
    response = IngestionJobListCreateView.as_view()(request, company_id=company_id)

    return response.status_code, (response.data or {}).get('id')


def _github_push(company):
    from sources.github_webhook import handle_github_event

    return handle_github_event('push', {
        'installation': {'id': company['installation']},
        'repository': {'id': company['repository']},
    })


def _new_document(company_id, item_id, ref):
    from sources.models import RawDocument

    text = f'벤치 새 원문 {ref}: 배포 일정이 바뀌었습니다.'
    RawDocument.objects.create(
        company_id=company_id,
        item_id=item_id,
        external_ref=f'new:{ref}',
        raw_text=text,
        content_hash=hashlib.sha256(text.encode('utf-8')).hexdigest(),
    )


class LoadGenerator:
    """W2 요청 부하. 측정 시작과 함께 회사마다 burst 회를 동시에 보내고, 그 뒤 interval 초마다
    회사별로 새 원문 1개와 요청 1회를 rounds 번 더 보낸다. 요청은 실제 Job 생성 경로를 그대로 탄다."""

    def __init__(self, companies, burst, clients, interval, rounds):
        # 뷰 모듈을 처음 import 하는 데 1초 넘게 걸린다. 측정 시작 전에 미리 불러 둔다.
        import rest_framework.test  # noqa: F401

        import sources.github_webhook  # noqa: F401
        import sources.views  # noqa: F401

        self.companies = companies
        self.burst = burst
        self.clients = clients
        self.interval = interval
        self.rounds = rounds
        self.records = []
        self.error = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        from django.conf import settings

        # 로컬 개발 설정에서 이 값이 켜져 있으면 요청 안에서 Job 을 바로 실행한다. 측정에서는 항상 Worker 가 처리한다.
        settings.INGESTION_RUN_INLINE = False
        self._thread.start()

        return self

    def join(self, timeout):
        if self._thread.ident is None:
            # 시작 전에 측정이 실패한 경우
            return True
        self._thread.join(timeout)

        return not self._thread.is_alive()

    # 회사 id → 그 회사 Owner. 스레드마다 자기 DB 연결로 읽는다.
    def _owners(self):
        from accounts.models import User

        users = User.objects.in_bulk([company['owner'] for company in self.companies.values()])

        return {company_id: users[company['owner']] for company_id, company in self.companies.items()}

    def _send(self, owners, company_id, path, phase):
        record = {'t': time.time(), 'phase': phase, 'company': int(company_id), 'path': path}
        try:
            if path == 'webhook_github':
                job = _github_push(self.companies[company_id])
                record['status'] = 'ok' if job else 'ignored'
                record['job'] = job.id if job else None
            else:
                provider = 'SLACK' if path == 'api_slack' else 'GITHUB'
                status, job_id = _post_collect(owners[company_id], int(company_id), provider)
                record['status'] = status
                record['job'] = job_id if status == 202 else None
        except Exception as exc:  # 요청 하나가 실패해도 나머지 부하는 계속 보낸다.
            record['error'] = repr(exc)
        record['end'] = time.time()

        return record

    def _client(self, requests, start):
        from django.db import connection

        try:
            owners = self._owners()
            start.wait(START_TIMEOUT_SECONDS)
            records = [self._send(owners, company_id, path, 'burst') for company_id, path in requests]
            with self._lock:
                self.records.extend(records)
        finally:
            connection.close()

    def _burst(self):
        # 회사를 번갈아 섞어서 클라이언트마다 여러 회사 요청을 보낸다.
        requests = [
            (company_id, BURST_PATHS[number % len(BURST_PATHS)])
            for number in range(self.burst)
            for company_id in self.companies
        ]
        start = threading.Barrier(self.clients)
        threads = [
            threading.Thread(target=self._client, args=(requests[index::self.clients], start))
            for index in range(self.clients)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _periodic(self, round_index):
        owners = self._owners()
        path = PERIODIC_PATHS[round_index % len(PERIODIC_PATHS)]
        source = 'GITHUB' if path == 'webhook_github' else 'SLACK'
        records = []
        for company_id, company in self.companies.items():
            # 새 변경이 생겨서 다시 요청하는 상황. 원문을 먼저 저장해 처리할 일이 생기게 한다.
            _new_document(int(company_id), company['items'][source], f'{round_index}.{company_id}')
            records.append(self._send(owners, company_id, path, 'periodic'))
        with self._lock:
            self.records.extend(records)

    def _run(self):
        from django.db import connection

        try:
            self._burst()
            for round_index in range(self.rounds):
                time.sleep(self.interval)
                self._periodic(round_index)
        except Exception as exc:
            self.error = repr(exc)
        finally:
            connection.close()
