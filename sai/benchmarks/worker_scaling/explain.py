"""Job 이력이 쌓인 상태에서 큐 쿼리의 실행 계획과 실행 시간을 본다 (계획서 Phase 5).

쿼리를 손으로 옮겨 적지 않는다. 실제 코드(claim_job, reap_stale_jobs, enqueue_job, lease.renew)를 트랜잭션 안에서
한 번 실행해 보낸 SQL 을 그대로 잡고 롤백한 뒤, 잡은 SQL 을 EXPLAIN (ANALYZE, BUFFERS) 로 여러 번 실행한다.
EXPLAIN ANALYZE 는 문장을 실제로 실행하므로(UPDATE, FOR UPDATE 포함) 매번 롤백한다.

개선 전 비교
- 개선 전 claim·reaper 는 지금 코드에 없어서 개선 전(develop 63fafd1)과 같은 조건의 QuerySet 으로 만든다
- 개선 전 스키마에는 부분 유니크 인덱스 2개와 claim 인덱스가 없었다. 같은 트랜잭션에서 세 인덱스를 지운 뒤
  EXPLAIN 하고 롤백한다 (PostgreSQL 은 DDL 도 트랜잭션 안에서 되돌린다). lease 컬럼 3개는 남지만 쓰지 않는
  nullable 컬럼이라 계획에 영향이 없다
- claim 인덱스(S3)만 지운 경우도 잰다. S3 이전(Phase 4) 스키마의 claim 이다

새 인덱스 후보를 시험할 때는 create_indexes 로 트랜잭션 안에서만 만들어 보고 롤백한다.
큐가 빈 상태(Worker 가 쉬면서 claim 을 되풀이)는 대기·실행 Job 을 지우고 통계를 다시 모은 뒤 잰다.
"""
import json
import random
import statistics
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .database import ensure_database, migrate, reset_data, use_bench_database
from .seed import company_key


DEFAULT_HISTORY = (1_000, 10_000, 100_000)
# 이력 Job 의 상태 비율. 운영에서 대부분은 성공한다.
HISTORY_STATUSES = (('SUCCEEDED', 90), ('PARTIAL', 5), ('FAILED', 5))
HISTORY_DAYS = 30
BULK_BATCH = 5_000

QUEUED_INDEX = 'uniq_queued_job_per_connection_kind'
RUNNING_INDEX = 'uniq_running_job_per_company'
# S3: claim 이 대기 Job 을 id 순으로 찾는 부분 인덱스 (sources 0016)
CLAIM_INDEX = 'queued_job_claim_order'
# 개선 전 스키마: Phase 2 의 부분 유니크 인덱스와 S3 의 claim 인덱스가 없다.
BEFORE_SCHEMA = (QUEUED_INDEX, RUNNING_INDEX, CLAIM_INDEX)
# S3 이전(Phase 4) 스키마: claim 인덱스만 없다.
BEFORE_CLAIM_INDEX = (CLAIM_INDEX,)

# 큐 상태. busy: 대기·실행 Job 이 있음. idle: 큐가 비어 Worker 가 쉬면서 claim 을 되풀이하는 상태
STATES = ('busy', 'idle')

# (큐 상태, 묶음, 설명, 잡은 SQL 이름, 지울 인덱스, 만들 인덱스)
QUERIES = (
    ('busy', 'claim', '개선 전 claim (회사 배타 없음, 개선 전 스키마)', 'before.claim', BEFORE_SCHEMA, ()),
    ('busy', 'claim', '개선 후 claim, claim 인덱스 없음 (S3 이전)', 'claim.select', BEFORE_CLAIM_INDEX, ()),
    ('busy', 'claim', '개선 후 claim + claim 인덱스 (S3)', 'claim.select', (), ()),
    ('busy', 'claim', '개선 후 claim, 부분 인덱스를 모두 지운 경우 (참고)', 'claim.select', BEFORE_SCHEMA, ()),
    ('busy', 'claim', 'claim 상태 변경 UPDATE (lease 발급)', 'claim.update', (), ()),
    ('busy', 'reaper', '개선 전 reaper 후보 조회 (개선 전 스키마)', 'before.reaper', BEFORE_SCHEMA, ()),
    ('busy', 'reaper', '개선 후 reaper 후보 조회 (lease 만료)', 'reaper.select', (), ()),
    ('busy', 'reaper', '개선 후 reaper 정리 UPDATE (CAS)', 'reaper.update', (), ()),
    ('busy', 'enqueue', 'enqueue 병합 대상 잠금 조회', 'enqueue.merge', (), ()),
    ('busy', 'heartbeat', 'heartbeat lease 연장 UPDATE', 'heartbeat.renew', (), ()),
    ('idle', 'claim', '빈 큐: 개선 전 claim (개선 전 스키마)', 'before.claim', BEFORE_SCHEMA, ()),
    ('idle', 'claim', '빈 큐: 개선 후 claim, claim 인덱스 없음 (S3 이전)', 'claim.select', BEFORE_CLAIM_INDEX, ()),
    ('idle', 'claim', '빈 큐: 개선 후 claim + claim 인덱스 (S3)', 'claim.select', (), ()),
)


class CaptureError(RuntimeError):
    pass


class _Rollback(Exception):
    pass


# 이력 Job 과 지금 큐 상태를 만든다.
# - 이력: 회사마다 돌아가며 끝난 Job (id 가 작을수록 오래됨)
# - QUEUED: 앞에서부터 queued 곳의 회사에 PROCESS Job 1개씩
# - RUNNING: 앞에서부터 running 곳의 회사. 이 회사들의 QUEUED 는 회사 배타로 claim 되지 않는다.
#   그중 앞 expired 개는 lease 가 이미 만료됐다(reaper 대상)
def seed_history(history, companies, queued, running, expired, seed=42):
    from django.db.models import F
    from django.utils import timezone

    from companies.models import Company
    from sources.models import Connection, IngestionJob

    if not 0 < expired < running < queued <= companies:
        raise ValueError('0 < expired < running < queued <= companies 여야 합니다')

    rng = random.Random(seed)
    now = timezone.now()
    company_rows = Company.objects.bulk_create([
        Company(name=f'이력 회사 {index:04d}', code=company_key(index)) for index in range(companies)
    ])
    connections = Connection.objects.bulk_create([
        Connection(
            company=company, kind=Connection.Kind.SLACK,
            display_name=f'history-{index:04d}', bot_token='xoxb-bench',
        )
        for index, company in enumerate(company_rows)
    ])

    statuses = [status for status, weight in HISTORY_STATUSES for _ in range(weight)]
    kinds = [IngestionJob.Kind.COLLECT, IngestionJob.Kind.PROCESS]
    span = HISTORY_DAYS * 24 * 3600

    def history_job(number):
        index = number % companies
        started = now - timedelta(seconds=span * (history - number) / history)
        completed = started + timedelta(seconds=rng.uniform(30, 300))

        return IngestionJob(
            company=company_rows[index],
            connection=connections[index],
            kind=rng.choice(kinds),
            status=rng.choice(statuses),
            progress=100,
            item_ids=[],
            started_at=started,
            completed_at=completed,
            lease_token=uuid.uuid4(),
            lease_expires_at=completed + timedelta(seconds=60),
            claimed_by='bench:history',
        )

    # 100만 건을 한 번에 만들면 모델 객체만으로 메모리를 크게 쓴다. 묶음마다 넣는다.
    for start in range(0, history, BULK_BATCH):
        IngestionJob.objects.bulk_create(
            [history_job(number) for number in range(start, min(start + BULK_BATCH, history))]
        )
    # created_at 은 auto_now_add 라 bulk_create 가 지금 시각으로 채운다. 시작 직전으로 되돌린다.
    IngestionJob.objects.update(created_at=F('started_at') - timedelta(seconds=2))

    IngestionJob.objects.bulk_create([
        IngestionJob(
            company=company_rows[index], connection=connections[index],
            kind=IngestionJob.Kind.PROCESS, status=IngestionJob.Status.QUEUED, item_ids=[],
        )
        for index in range(queued)
    ])
    running_jobs = IngestionJob.objects.bulk_create([
        IngestionJob(
            company=company_rows[index], connection=connections[index],
            kind=IngestionJob.Kind.COLLECT, status=IngestionJob.Status.RUNNING, item_ids=[],
            started_at=now - timedelta(seconds=30),
            lease_token=uuid.uuid4(),
            lease_expires_at=now + timedelta(seconds=-10 if index < expired else 120),
            claimed_by='bench:running',
        )
        for index in range(running)
    ])

    return {
        'alive_job': running_jobs[expired],
        'merge_company': company_rows[0],
        'merge_connection': connections[0],
    }


# 병렬 VACUUM 은 정리할 행 목록을 동적 공유 메모리(/dev/shm)에 둔다. Docker 컨테이너 기본 /dev/shm 은 64MB 라
# 이력 100만 건에서 "could not resize shared memory segment" 로 실패한다. 한 프로세스로 정리한다.
def vacuum_analyze():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute('VACUUM (ANALYZE, PARALLEL 0) sources_ingestionjob')


def table_size():
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*), pg_relation_size('sources_ingestionjob'), "
            "pg_indexes_size('sources_ingestionjob') FROM sources_ingestionjob"
        )
        rows, table_bytes, index_bytes = cursor.fetchone()

    return {'rows': rows, 'table_bytes': table_bytes, 'index_bytes': index_bytes}


# action 을 트랜잭션 안에서 실행하고 보낸 SQL(값이 채워진 문장)을 돌려준다. 실행 결과는 롤백한다.
def capture(action):
    from django.db import connection, transaction
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as context:
        try:
            with transaction.atomic():
                action()
                raise _Rollback
        except _Rollback:
            pass

    return [query['sql'] for query in context.captured_queries if query['sql']]


def first_statement(statements, verb, contains=None):
    for sql in statements:
        if sql.lstrip().upper().startswith(verb) and (contains is None or contains in sql):
            return sql

    raise CaptureError(f'{verb} {contains or ""} 문장을 찾지 못했습니다: {statements}')


def capture_statements(fixture):
    from django.db.models import Q
    from django.utils import timezone

    from sources.lease import renew
    from sources.models import IngestionJob
    from sources.queue import enqueue_job
    from sources.worker import STALE_AFTER, claim_job, reap_stale_jobs

    claim = capture(lambda: claim_job() or _missing('claim 할 Job'))
    reap = capture(lambda: reap_stale_jobs() or _missing('정리할 Job'))
    merge = capture(lambda: enqueue_job(
        fixture['merge_company'], fixture['merge_connection'], IngestionJob.Kind.PROCESS, [1]
    ))
    renewal = capture(lambda: renew(fixture['alive_job']) or _missing('연장할 Job'))

    # 개선 전(develop 63fafd1)의 claim·reaper 조건
    before_claim = capture(lambda: (
        IngestionJob.objects.select_for_update(skip_locked=True)
        .filter(status=IngestionJob.Status.QUEUED)
        .order_by('id')
        .first()
    ))
    cutoff = timezone.now() - STALE_AFTER
    before_reaper = capture(lambda: list(IngestionJob.objects.filter(
        Q(started_at__lt=cutoff) | Q(started_at__isnull=True, created_at__lt=cutoff),
        status=IngestionJob.Status.RUNNING,
    )))

    return {
        'claim.select': first_statement(claim, 'SELECT', 'SKIP LOCKED'),
        'claim.update': first_statement(claim, 'UPDATE'),
        'reaper.select': first_statement(reap, 'SELECT'),
        'reaper.update': first_statement(reap, 'UPDATE'),
        'enqueue.merge': first_statement(merge, 'SELECT', 'FOR UPDATE'),
        'heartbeat.renew': first_statement(renewal, 'UPDATE'),
        'before.claim': first_statement(before_claim, 'SELECT', 'SKIP LOCKED'),
        'before.reaper': first_statement(before_reaper, 'SELECT'),
    }


def _missing(what):
    raise CaptureError(f'{what}이 없습니다. 시드를 확인하세요')


def explain(sql, drop_indexes=(), create_indexes=()):
    from django.db import connection, transaction

    with transaction.atomic():
        with connection.cursor() as cursor:
            for name in drop_indexes:
                cursor.execute(f'DROP INDEX {connection.ops.quote_name(name)}')
            for statement in create_indexes:
                cursor.execute(statement)
            cursor.execute(f'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}')
            plan = cursor.fetchone()[0]
        transaction.set_rollback(True)

    if isinstance(plan, str):
        plan = json.loads(plan)

    return plan[0]


def _nodes(node):
    yield node
    for child in node.get('Plans', []):
        yield from _nodes(child)


def _label(node):
    target = node.get('Index Name') or node.get('Relation Name')

    return f'{node["Node Type"]}({target})' if target else node['Node Type']


# EXPLAIN (FORMAT JSON) 결과 하나를 표에 쓸 값으로 줄인다. Rows Removed by Filter 는 반복(loop)당 평균이라 곱한다.
def summarize_plan(plan):
    nodes = list(_nodes(plan['Plan']))
    top = plan['Plan']

    return {
        'nodes': ' → '.join(_label(node) for node in nodes),
        'indexes': sorted({node['Index Name'] for node in nodes if node.get('Index Name')}),
        'seq_scans': sum(1 for node in nodes if node['Node Type'] == 'Seq Scan'),
        'rows_removed_by_filter': sum(
            round(node.get('Rows Removed by Filter', 0) * node.get('Actual Loops', 1)) for node in nodes
        ),
        'shared_hit_blocks': top.get('Shared Hit Blocks', 0),
        'shared_read_blocks': top.get('Shared Read Blocks', 0),
        'planning_ms': plan.get('Planning Time'),
        'execution_ms': plan.get('Execution Time'),
    }


def measure(sql, drop_indexes, create_indexes, repeat):
    plans = [explain(sql, drop_indexes, create_indexes) for _ in range(repeat)]
    summaries = [summarize_plan(plan) for plan in plans]
    executions = [summary['execution_ms'] for summary in summaries]

    return {
        **summaries[-1],
        'execution_ms': statistics.median(executions),
        'execution_ms_min': min(executions),
        'execution_ms_max': max(executions),
        'planning_ms': statistics.median(summary['planning_ms'] for summary in summaries),
        'plan': plans[-1],
    }


# 대기·실행 Job 을 지워 큐를 비운다. 통계도 다시 모아 플래너가 빈 큐를 알게 한다.
def empty_queue():
    from sources.models import IngestionJob

    IngestionJob.objects.filter(
        status__in=[IngestionJob.Status.QUEUED, IngestionJob.Status.RUNNING]
    ).delete()
    vacuum_analyze()


def explain_history(history, options):
    reset_data()

    return measure_history(history, options)


# 빈 DB 에서 이력을 넣고 잰다. reset_data 는 _bench DB 에서만 돌므로 테스트는 이 함수를 바로 부른다.
def measure_history(history, options):
    fixture = seed_history(
        history, options.companies, options.queued, options.running, options.expired, options.seed
    )
    vacuum_analyze()
    statements = capture_statements(fixture)
    tables = {}
    rows = []
    for state in STATES:
        if state == 'idle':
            empty_queue()
        tables[state] = table_size()
        for query_state, group, label, name, drop_indexes, create_indexes in QUERIES:
            if query_state != state:
                continue
            rows.append({
                'state': state,
                'group': group,
                'label': label,
                'statement': name,
                'dropped_indexes': list(drop_indexes),
                'created_indexes': list(create_indexes),
                **measure(statements[name], drop_indexes, create_indexes, options.repeat),
            })

    return {'history': history, 'tables': tables, 'statements': statements, 'queries': rows}


def _ms(value):
    return '-' if value is None else f'{value:.3f}'


def markdown_table(output):
    results = sorted(output['results'], key=lambda item: item['history'])
    largest = results[-1]
    header = ['쿼리'] + [f'이력 {item["history"]:,}건 (ms)' for item in results] + [
        f'실행 계획 (이력 {largest["history"]:,}건)', '필터로 버린 행', '읽은 블록',
    ]
    lines = ['| ' + ' | '.join(header) + ' |', '|' + '|'.join([' --- '] * len(header)) + '|']
    for index, query in enumerate(largest['queries']):
        cells = [query['label']]
        cells += [_ms(item['queries'][index]['execution_ms']) for item in results]
        cells += [
            query['nodes'],
            str(query['rows_removed_by_filter']),
            str(query['shared_hit_blocks'] + query['shared_read_blocks']),
        ]
        lines.append('| ' + ' | '.join(cells) + ' |')

    return '\n'.join(lines)


def run(options, report=print):
    from .runner import DEFAULT_OUTPUT_DIR, environment

    use_bench_database(options.database)
    if ensure_database():
        report(f'벤치마크 DB 를 만들었습니다: {options.database}')
    migrate()

    env = environment()
    results = []
    for history in options.history:
        result = explain_history(history, options)
        results.append(result)
        report(f'이력 {history:,}건: 표 {result["tables"]["busy"]["rows"]:,}행 측정 완료')

    output = {
        'kind': 'explain',
        'environment': env,
        'config': {
            'history': list(options.history),
            'companies': options.companies,
            'queued': options.queued,
            'running': options.running,
            'expired': options.expired,
            'repeat': options.repeat,
            'seed': options.seed,
        },
        'results': results,
    }
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    output_dir = Path(options.output_dir or DEFAULT_OUTPUT_DIR)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f'{stamp}-{env["commit"] or "nocommit"}-explain.json'
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    report(markdown_table(output))
    report(f'결과 저장: {path}')

    return output, path
