import json
import math
import statistics
from collections import Counter, defaultdict


TERMINAL_STATUSES = {'SUCCEEDED', 'PARTIAL', 'FAILED'}

# 반복 측정 결과를 하나로 묶을 때 중앙값을 내는 지표. 경로는 run 결과 dict 의 키를 점으로 이은 것이다.
SUMMARY_PATHS = (
    'jobs.makespan_seconds',
    'jobs.throughput_per_minute',
    'jobs.wait.mean',
    'jobs.wait.p50',
    'jobs.wait.p95',
    'jobs.run.mean',
    'jobs.run.p95',
    'jobs.failure_rate',
    'jobs.partial_rate',
    'jobs.unfinished',
    'jobs.total',
    'jobs.same_company_overlap.pairs',
    'jobs.same_company_overlap.seconds',
    'jobs.queued_duplicates.max_queued',
    'jobs.queued_duplicates.keys_with_extra',
    'processing.duplicate_documents',
    'processing.extra_processings',
    'requests.total',
    'faults.reaped',
    'faults.finished_after_reap',
    'faults.overwritten',
    'faults.stuck_seconds',
    'faults.reap_delay_seconds',
    'faults.fenced',
    'faults.heartbeats',
    'database.lock_wait.max',
    'database.lock_wait.samples_with_wait',
    'database.commits',
    'database.rollbacks',
    'database.deadlocks',
    'database.container.cpu_percent_mean',
    'database.container.cpu_percent_max',
    'database.container.memory_bytes_max',
    'workers.cpu_seconds_total',
    'workers.peak_memory_bytes_max',
    'workers.claim_retries.total',
)

# sources.worker.claim_job 이 같은 회사 Job 이 먼저 시작돼 claim 을 다시 고를 때 남기는 INFO 로그.
CLAIM_RETRY_MESSAGE = '같은 회사 작업이 먼저 시작돼 다시 고릅니다'

# docker stats 의 메모리 표기 단위 (go-units: 10진 kB·MB·GB, 2진 KiB·MiB·GiB)
SIZE_UNITS = {
    'B': 1,
    'kB': 1000, 'KB': 1000, 'MB': 1000 ** 2, 'GB': 1000 ** 3, 'TB': 1000 ** 4,
    'KiB': 1024, 'MiB': 1024 ** 2, 'GiB': 1024 ** 3, 'TiB': 1024 ** 4,
}


# numpy 기본값(linear)과 같은 방식. 표본이 64개 정도라 보간 방식에 따라 p95가 꽤 달라지므로 방식을 고정한다.
def percentile(values, q):
    if not values:
        return None

    ordered = sorted(values)
    position = (len(ordered) - 1) * q / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])

    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def describe(values):
    values = [value for value in values if value is not None]
    if not values:
        return {'count': 0, 'mean': None, 'p50': None, 'p95': None, 'max': None}

    return {
        'count': len(values),
        'mean': statistics.fmean(values),
        'p50': percentile(values, 50),
        'p95': percentile(values, 95),
        'max': float(max(values)),
    }


def _overlap_seconds(first, second):
    return max(0.0, min(first[1], second[1]) - max(first[0], second[0]))


# 같은 회사 Job 의 실행 구간 [started, completed] 가 겹친 쌍. 끝과 시작이 맞닿은 것은 겹침이 아니다.
# 회사 단위 AI 단계는 회사 전체 데이터를 읽고 쓰므로, 겹쳤다면 같은 데이터를 두 Worker 가 동시에 처리한 것이다.
def company_overlap(jobs):
    intervals = defaultdict(list)
    for job in jobs:
        if job['started'] is None or job['completed'] is None:
            continue
        intervals[job['company']].append((job['started'], job['completed']))

    pairs = 0
    seconds = 0.0
    companies = set()
    for company, spans in intervals.items():
        spans.sort()
        for index, first in enumerate(spans):
            for second in spans[index + 1:]:
                overlap = _overlap_seconds(first, second)
                if overlap > 0:
                    pairs += 1
                    seconds += overlap
                    companies.add(company)

    return {'pairs': pairs, 'seconds': seconds, 'companies': len(companies)}


# 같은 (회사, 연결, 종류)에 QUEUED 로 동시에 존재한 Job 수의 최댓값. 1을 넘으면 중복 생성이다.
# QUEUED 구간은 [created, started) 이고, 시작하지 못한 Job 은 측정이 끝날 때까지 QUEUED 로 본다.
def queued_duplicates(jobs):
    spans = defaultdict(list)
    for job in jobs:
        end = job['started'] if job['started'] is not None else job['completed']
        key = (job['company'], job.get('connection'), job.get('kind'))
        spans[key].append((job['created'], math.inf if end is None else end))

    max_queued = 0
    keys_with_extra = 0
    for intervals in spans.values():
        # 같은 시각이면 끝(-1)을 시작(+1)보다 먼저 센다. 맞닿은 구간은 겹침이 아니다.
        points = sorted(
            [(start, 1) for start, _ in intervals] + [(end, -1) for _, end in intervals]
        )
        current = peak = 0
        for _, delta in points:
            current += delta
            peak = max(peak, current)
        max_queued = max(max_queued, peak)
        keys_with_extra += peak > 1

    return {
        'keys': len(spans),
        'jobs_per_key_max': max((len(intervals) for intervals in spans.values()), default=0),
        'max_queued': max_queued,
        'keys_with_extra': keys_with_extra,
    }


# jobs 는 DB Job 행을 기준 시각(측정 시작)부터의 초로 바꾼 dict 목록이다.
# 키: id, company, connection, kind, status, created, started, completed (값이 없으면 None)
def job_metrics(jobs):
    total = len(jobs)
    finished = [
        job for job in jobs
        if job['status'] in TERMINAL_STATUSES and job['completed'] is not None
    ]
    waits = [job['started'] - job['created'] for job in jobs if job['started'] is not None]
    runs = [job['completed'] - job['started'] for job in finished if job['started'] is not None]

    makespan = None
    if finished:
        makespan = max(job['completed'] for job in finished) - min(job['created'] for job in jobs)

    statuses = Counter(job['status'] for job in jobs)

    return {
        'total': total,
        'finished': len(finished),
        'unfinished': total - len(finished),
        'status_counts': dict(sorted(statuses.items())),
        'failure_rate': statuses['FAILED'] / total if total else None,
        'partial_rate': statuses['PARTIAL'] / total if total else None,
        'makespan_seconds': makespan,
        'throughput_per_minute': len(finished) / makespan * 60 if makespan else None,
        'wait': describe(waits),
        'run': describe(runs),
        'same_company_overlap': company_overlap(jobs),
        'queued_duplicates': queued_duplicates(jobs),
    }


# 같은 원문을 분류 단계에서 두 번 이상 처리한 횟수. 순서대로 실행되면 뒤 Job 은 이미 분류된 원문을 읽지 않으므로
# 중복은 같은 회사 Job 이 겹쳐 돌 때만 생긴다. 분류는 원문마다 LLM 을 부르는 단계라 중복이 곧 비용이다.
def duplicate_processing(events):
    counts = Counter()
    for event in events:
        if event.get('type') == 'stage' and event.get('stage') == 'classify' and not event.get('failed'):
            counts.update(event.get('documents') or [])

    repeated = [count for count in counts.values() if count > 1]

    return {
        'documents': len(counts),
        'duplicate_documents': len(repeated),
        'extra_processings': sum(count - 1 for count in repeated),
    }


# W2 부하 생성기가 남긴 요청 기록. path 는 요청 경로(api_slack, api_github, webhook_github)다.
def request_summary(records):
    return {
        'total': len(records),
        'by_path': dict(sorted(Counter(record['path'] for record in records).items())),
        'errors': sum(1 for record in records if record.get('error')),
        'distinct_jobs': len({record['job'] for record in records if record.get('job') is not None}),
    }


# W3: reaper 가 정리한 Job 과 그 뒤에 일어난 일. events 는 Worker 기록(job_start, job, heartbeat, fenced)과
# 스케줄러 기록(reap), fault 는 runner 가 넣은 장애 기록이다. 시각은 모두 측정 시작부터의 초다.
# 장애가 실제로 대상 Worker 에 걸렸는지 본다. kill 이면 대상 Job 을 끝내지 못해야 하고, pause 면 재개한 뒤에 끝내야 한다.
# 멈춘 동안 끝났다면 Worker 가 아닌 다른 프로세스(예: 런처)를 멈춘 것이다. 장애가 없으면 None.
def fault_applied(fault, events):
    if fault is None:
        return None
    end = next(
        (
            event['end'] for event in events
            if event.get('type') == 'job'
            and event['job'] == fault['job'] and event['worker'] == fault['worker']
        ),
        None,
    )
    if fault['kind'] == 'kill':
        return end is None

    return end is not None and end >= fault['resumed_at']


# reaper 가 정리해도 되는 가장 이른 시각. lease 가 없으면 시작 후 STALE, 있으면 마지막 연장(없으면 claim) 후 LEASE 다.
# 두 시간은 같은 값(--stale-seconds)을 쓴다. 연장 시각은 Worker 가 연장 직후 남긴 호스트 시각이라 ms 단위로 어긋날 수 있다.
def _reapable_at(job, events, until, stale_seconds):
    started = job.get('started')
    base = started
    if job.get('leased'):
        renewals = [
            event['time'] for event in events
            if event.get('type') == 'heartbeat' and event['job'] == job['id']
            and event.get('renewed') and event['time'] <= until
        ]
        base = max(renewals, default=started)

    return None if base is None else base + stale_seconds


def fault_metrics(jobs, events, fault, stale_seconds):
    jobs_by_id = {job['id']: job for job in jobs}
    finished = {event['job']: event for event in events if event.get('type') == 'job'}

    details = []
    for reap in sorted(
        (event for event in events if event.get('type') == 'reap'), key=lambda event: event['time']
    ):
        job = jobs_by_id.get(reap['job']) or {'id': reap['job']}
        run_end = finished.get(reap['job'])
        reapable_at = _reapable_at(job, events, reap['time'], stale_seconds)
        details.append({
            'job': reap['job'],
            'reaped_at': reap['time'],
            # 정리해도 되는 시각(STALE 또는 lease 만료)이 지난 뒤 reaper 가 실제로 돌기까지 더 걸린 시간.
            'reap_delay_seconds': None if reapable_at is None else reap['time'] - reapable_at,
            # 정리된 뒤에 원래 Worker 가 run_job 을 끝냈다. 죽은 것이 아니라 살아 있거나 멈춰 있었다.
            'finished_after_reap': run_end is not None and run_end['end'] > reap['time'],
            'final_status': job.get('status'),
        })

    stuck = None
    if fault and fault.get('kind') == 'kill':
        target = next((item for item in details if item['job'] == fault['job']), None)
        if target is not None:
            stuck = target['reaped_at'] - fault['at']

    delays = [item['reap_delay_seconds'] for item in details if item['reap_delay_seconds'] is not None]

    return {
        'fault': fault,
        'applied': fault_applied(fault, events),
        'reaped': len(details),
        'finished_after_reap': sum(1 for item in details if item['finished_after_reap']),
        # reaper 가 FAILED 로 정리했는데 최종 상태가 FAILED 가 아니면 원래 Worker 가 덮어쓴 것이다.
        'overwritten': sum(1 for item in details if item['final_status'] != 'FAILED'),
        # 죽은 Worker 의 Job 이 RUNNING 으로 남아 있던 시간 (W3-kill)
        'stuck_seconds': stuck,
        'reap_delay_seconds': max(delays) if delays else None,
        # 소유권을 잃고 깨어난 Worker 가 상태·마무리 기록을 쓰지 않고 멈춘 횟수 (fencing)
        'fenced': sum(1 for event in events if event.get('type') == 'fenced'),
        # 성공한 lease 연장 횟수. 장시간 Job 이 정리되지 않은 이유다.
        'heartbeats': sum(
            1 for event in events if event.get('type') == 'heartbeat' and event.get('renewed')
        ),
        'details': details,
    }


# events 는 Worker 가 남긴 jsonl 기록, usages 는 Worker 종료 시 남긴 CPU·메모리 기록이다.
def worker_metrics(events, usages, worker_count):
    processed = Counter()
    busy = defaultdict(float)
    for event in events:
        if event.get('type') != 'job':
            continue
        processed[event['worker']] += 1
        busy[event['worker']] += event['end'] - event['start']

    usage_by_worker = {usage['worker']: usage for usage in usages}
    cpu = [usage_by_worker.get(worker, {}).get('cpu_seconds') for worker in range(worker_count)]
    memory = [
        usage_by_worker.get(worker, {}).get('peak_memory_bytes') for worker in range(worker_count)
    ]
    known_cpu = [value for value in cpu if value is not None]
    known_memory = [value for value in memory if value is not None]

    return {
        'count': worker_count,
        'jobs_per_worker': [processed.get(worker, 0) for worker in range(worker_count)],
        'busy_seconds': [busy.get(worker, 0.0) for worker in range(worker_count)],
        'cpu_seconds': cpu,
        'cpu_seconds_total': sum(known_cpu) if known_cpu else None,
        'peak_memory_bytes': memory,
        'peak_memory_bytes_max': max(known_memory) if known_memory else None,
    }


# logs 는 Worker 순서대로 각 Worker 로그 전체 문자열이다. 개선 전 코드는 이 로그가 없어 항상 0이다.
def claim_retries(logs):
    counts = [log.count(CLAIM_RETRY_MESSAGE) for log in logs]

    return {'per_worker': counts, 'total': sum(counts)}


def parse_size(text):
    number = text.rstrip('BKMGTikb')
    unit = text[len(number):]
    if unit not in SIZE_UNITS:
        raise ValueError(f'알 수 없는 크기 단위: {text!r}')

    return float(number) * SIZE_UNITS[unit]


# `docker stats --no-stream --format "{{json .}}" 컨테이너` 한 줄. CPU % 는 코어 하나가 100% 라 100을 넘을 수 있다.
def parse_container_stats(line):
    stats = json.loads(line)
    used = stats['MemUsage'].split('/')[0].strip()

    return {
        'cpu_percent': float(stats['CPUPerc'].rstrip('%')),
        'memory_bytes': parse_size(used),
    }


def container_summary(samples):
    cpu = [sample['cpu_percent'] for sample in samples]
    memory = [sample['memory_bytes'] for sample in samples]

    return {
        'samples': len(samples),
        'cpu_percent_mean': statistics.fmean(cpu) if cpu else None,
        'cpu_percent_p95': percentile(cpu, 95),
        'cpu_percent_max': max(cpu, default=None),
        'memory_bytes_max': max(memory, default=None),
    }


# samples 는 (Lock 대기 연결 수, active 연결 수) 튜플 목록이다.
def lock_wait_summary(samples):
    waiting = [sample[0] for sample in samples]
    active = [sample[1] for sample in samples]

    return {
        'samples': len(samples),
        'samples_with_wait': sum(1 for value in waiting if value > 0),
        'max': max(waiting, default=0),
        'mean': statistics.fmean(waiting) if waiting else 0.0,
        'active_max': max(active, default=0),
    }


def dig(data, path):
    for key in path.split('.'):
        if not isinstance(data, dict):
            return None
        data = data.get(key)

    return data


def median_summary(runs, paths=SUMMARY_PATHS):
    summary = {}
    for path in paths:
        values = [value for value in (dig(run, path) for run in runs) if value is not None]
        summary[path] = statistics.median(values) if values else None

    return summary


# 확장 배율 T1/Tn 과 효율 (T1/Tn)/n. 기준 makespan 은 같은 시나리오의 Worker 1개 결과다.
def scaling(base_makespan, makespan, workers):
    if not base_makespan or not makespan or not workers:
        return None, None

    speedup = base_makespan / makespan

    return speedup, speedup / workers
