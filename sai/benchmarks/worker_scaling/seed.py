import hashlib


SCENARIOS = ('W1', 'W1-skew')

# W1-skew 의 긴 Job 이 짧은 Job 보다 몇 배 오래 걸리는지.
SKEW_FACTOR = 8.0


# 회사 순번별 지연 배수. 모든 회사가 Job 을 하나씩 가진다.
def company_weights(scenario, companies):
    if scenario not in SCENARIOS:
        raise ValueError(f'알 수 없는 시나리오: {scenario}')
    if companies < 1:
        raise ValueError('회사는 1곳 이상이어야 합니다')

    weights = [1.0] * companies
    if scenario == 'W1-skew':
        # 긴 Job 을 가장 먼저 넣는다. claim 이 id 순이라 단일 Worker 에서는 나머지가 모두 그 뒤에 선다.
        weights[0] = SKEW_FACTOR

    return weights


def company_key(index):
    return f'BENCH{index:04d}'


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
                content_hash=hashlib.sha256(text.encode('utf-8')).hexdigest(),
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
