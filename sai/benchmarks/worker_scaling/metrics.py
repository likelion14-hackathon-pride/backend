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
    'jobs.same_company_overlap.pairs',
    'jobs.same_company_overlap.seconds',
    'database.lock_wait.max',
    'database.lock_wait.samples_with_wait',
    'database.rollbacks',
    'database.deadlocks',
    'workers.cpu_seconds_total',
    'workers.peak_memory_bytes_max',
)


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


# jobs 는 DB Job 행을 기준 시각(측정 시작)부터의 초로 바꾼 dict 목록이다.
# 키: id, company, status, created, started, completed (값이 없으면 None)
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
