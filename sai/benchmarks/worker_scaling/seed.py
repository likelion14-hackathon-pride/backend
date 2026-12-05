import hashlib


# W1: 확장성, W2: 생성·실행 정합성, W3-*: 장애 (계획서 10-3)
SCENARIOS = ('W1', 'W1-skew', 'W2', 'W3-long', 'W3-kill', 'W3-pause')
FAULT_SCENARIOS = {'W3-long': 'long', 'W3-kill': 'kill', 'W3-pause': 'pause'}

DEFAULT_COMPANIES = {
    'W1': 64,
    'W1-skew': 64,
    'W2': 8,
    'W3-long': 9,
    'W3-kill': 9,
    'W3-pause': 9,
}

# W1-skew 의 긴 Job 이 짧은 Job 보다 몇 배 오래 걸리는지.
SKEW_FACTOR = 8.0

# W3-long 의 긴 Job 은 STALE 기준 시간의 약 3배를 돈다 (계획서 10-8).
LONG_JOB_STALE_MULTIPLE = 3.0

# W3-kill·pause 의 대상 Job. 장애를 넣는 순간 아직 단계를 실행 중이어야 하므로 짧은 Job 보다 길게 잡는다.
FAULT_TARGET_FACTOR = 5.0

# W2 GitHub 연결의 installation id 와 레포 id. 웹훅 payload 가 이 값으로 연결과 레포를 찾는다.
GITHUB_INSTALLATION_BASE = 900000
GITHUB_REPOSITORY_BASE = 700000


def owner_email(index):
    return f'bench-owner-{index:04d}@example.com'


# W3 대상 Job 의 지연 배수. W3-long 은 STALE 의 3배가 되도록 Job 하나의 기준 지연에서 거꾸로 계산한다.
def fault_target_factor(fault, stale_seconds, job_seconds):
    if fault == 'long':
        return LONG_JOB_STALE_MULTIPLE * stale_seconds / job_seconds

    return FAULT_TARGET_FACTOR


# 회사 순번별 지연 배수. W1·W3 는 모든 회사가 Job 을 하나씩 가진다.
def company_weights(scenario, companies, target_factor=None):
    if scenario not in SCENARIOS:
        raise ValueError(f'알 수 없는 시나리오: {scenario}')
    if companies < 1:
        raise ValueError('회사는 1곳 이상이어야 합니다')

    weights = [1.0] * companies
    if scenario == 'W1-skew':
        # 긴 Job 을 가장 먼저 넣는다. claim 이 id 순이라 단일 Worker 에서는 나머지가 모두 그 뒤에 선다.
        weights[0] = SKEW_FACTOR
    elif scenario in FAULT_SCENARIOS:
        # 장애 대상도 가장 먼저 넣어 첫 claim 에서 바로 실행되게 한다.
        weights[0] = target_factor or FAULT_TARGET_FACTOR

    return weights


def company_key(index):
    return f'BENCH{index:04d}'


def _content_hash(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


# 회사마다 Slack 연결 1개, 채널 1개, 미분류 원문 k개를 만들고 PROCESS Job 을 QUEUED 로 한꺼번에 넣는다.
# PROCESS Job 은 웹훅이 이미 받아 둔 원문만 처리하므로 Slack API 를 부르지 않는다.
# 미분류 원문이 있어야 has_pending_work 가 참이 되어 AI 단계까지 실제 경로를 탄다.
def seed(weights, documents_per_company):
    from companies.models import Company
    from sources.models import Connection, IngestionJob, Item, RawDocument

    companies = Company.objects.bulk_create([
        Company(name=f'벤치 회사 {index:03d}', code=company_key(index))
        for index in range(len(weights))
    ])
    connections = Connection.objects.bulk_create([
        Connection(
            company=company,
            kind=Connection.Kind.SLACK,
            display_name=f'bench-{index:03d}',
            bot_token='xoxb-bench',
        )
        for index, company in enumerate(companies)
    ])
    items = Item.objects.bulk_create([
        Item(
            company=company,
            connection=connection,
            external_id=f'C{index:04d}',
            label=f'#bench-{index:03d}',
        )
        for index, (company, connection) in enumerate(zip(companies, connections))
    ])

    documents = []
    for index, (company, item) in enumerate(zip(companies, items)):
        for number in range(documents_per_company):
            text = f'벤치 회사 {index:03d} 채널 메시지 {number:03d}: 배포 전에는 리뷰를 받는다.'
            documents.append(RawDocument(
                company=company,
                item=item,
                external_ref=f'{index:04d}.{number:04d}',
                raw_text=text,
                content_hash=_content_hash(text),
            ))
    RawDocument.objects.bulk_create(documents)

    # 순서대로 만들어야 id 순서가 회사 순번과 같아진다.
    IngestionJob.objects.bulk_create([
        IngestionJob(
            company=company,
            connection=connection,
            kind=IngestionJob.Kind.PROCESS,
            status=IngestionJob.Status.QUEUED,
            item_ids=[item.id],
        )
        for company, connection, item in zip(companies, connections, items)
    ])

    return {
        str(company.id): {'key': company_key(index), 'weight': weight}
        for index, (company, weight) in enumerate(zip(companies, weights))
    }


# W2: 회사마다 Slack 채널 1개와 GitHub 레포 1개, 각각 미분류 원문 k개. Job 은 만들지 않는다.
# Job 은 측정 중에 수집 API 와 GitHub 웹훅 요청이 만든다. 계정 하나는 회사 하나에만 속하므로 회사마다 Owner 를 만든다.
def seed_two_sources(companies, documents_per_item):
    from django.contrib.auth.hashers import make_password

    from accounts.models import Membership, User
    from companies.models import Company
    from sources.models import Connection, Item, RawDocument

    created = Company.objects.bulk_create([
        Company(name=f'벤치 회사 {index:03d}', code=company_key(index))
        for index in range(companies)
    ])
    # 로그인하지 않는 계정이다. 비밀번호 해시 계산을 건너뛰도록 사용할 수 없는 비밀번호를 넣는다.
    owners = User.objects.bulk_create([
        User(email=owner_email(index), display_name=f'벤치 대표 {index:03d}', password=make_password(None))
        for index in range(companies)
    ])
    Membership.objects.bulk_create([
        Membership(user=owner, company=company, role=Membership.Role.OWNER)
        for owner, company in zip(owners, created)
    ])
    slack = Connection.objects.bulk_create([
        Connection(
            company=company, kind=Connection.Kind.SLACK,
            display_name=f'bench-{index:03d}', bot_token='xoxb-bench',
        )
        for index, company in enumerate(created)
    ])
    github = Connection.objects.bulk_create([
        Connection(
            company=company, kind=Connection.Kind.GITHUB,
            display_name=f'bench-{index:03d}',
            external_workspace_id=str(GITHUB_INSTALLATION_BASE + index),
        )
        for index, company in enumerate(created)
    ])
    channels = Item.objects.bulk_create([
        Item(
            company=company, connection=connection,
            external_id=f'C{index:04d}', label=f'#bench-{index:03d}',
        )
        for index, (company, connection) in enumerate(zip(created, slack))
    ])
    repositories = Item.objects.bulk_create([
        Item(
            company=company, connection=connection,
            external_id=str(GITHUB_REPOSITORY_BASE + index), label=f'bench/repo-{index:03d}',
        )
        for index, (company, connection) in enumerate(zip(created, github))
    ])

    documents = []
    for index, (company, channel, repository) in enumerate(zip(created, channels, repositories)):
        for item, prefix in ((channel, 'slack'), (repository, 'github')):
            for number in range(documents_per_item):
                text = f'벤치 회사 {index:03d} {prefix} 원문 {number:03d}: 배포 전에는 리뷰를 받는다.'
                documents.append(RawDocument(
                    company=company,
                    item=item,
                    external_ref=f'{prefix}:{index:04d}.{number:04d}',
                    raw_text=text,
                    content_hash=_content_hash(text),
                ))
    RawDocument.objects.bulk_create(documents)

    return {
        str(company.id): {
            'key': company_key(index),
            'weight': 1.0,
            'owner': owner.id,
            'items': {'SLACK': channel.id, 'GITHUB': repository.id},
            'installation': GITHUB_INSTALLATION_BASE + index,
            'repository': GITHUB_REPOSITORY_BASE + index,
        }
        for index, (company, owner, channel, repository) in enumerate(
            zip(created, owners, channels, repositories)
        )
    }
