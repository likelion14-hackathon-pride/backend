import json
import os
import platform
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .database import (
    database_stats,
    ensure_database,
    lock_wait_sample,
    migrate,
    reset_data,
    server_version,
    use_bench_database,
)
from .metrics import (
    job_metrics,
    lock_wait_summary,
    median_summary,
    worker_metrics,
)
from .seed import company_weights, seed


SAI_DIR = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = SAI_DIR / 'benchmarks' / 'results' / 'worker_scaling'

READY_TIMEOUT_SECONDS = 120
LOCK_SAMPLE_SECONDS = 0.2
# Worker 가 끝난 뒤 pg_stat_database 통계가 반영될 때까지 잠깐 기다린다.
STATS_SETTLE_SECONDS = 1.0


class RunError(RuntimeError):
    pass


def _fmt(value, digits=2):
    return '-' if value is None else f'{value:.{digits}f}'


def _git(*args):
    try:
        return subprocess.run(
            ['git', *args], cwd=SAI_DIR, capture_output=True, text=True,
            encoding='utf-8', check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


# 결과를 다시 해석할 때 필요한 실행 환경. 호스트 이름 같은 식별 정보는 남기지 않는다.
def environment():
    import django

    status = _git('status', '--porcelain')

    return {
        'commit': _git('rev-parse', '--short', 'HEAD'),
        'dirty': bool(status) if status is not None else None,
        'python': platform.python_version(),
        'django': django.get_version(),
        'postgres': server_version(),
        'os': f'{platform.system()} {platform.release()}',
        'machine': platform.machine(),
        'cpu_count': os.cpu_count(),
    }


class LockMonitor:
    def __init__(self, interval=LOCK_SAMPLE_SECONDS):
        self.interval = interval
        self.samples = []
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        from django.db import connection

        try:
            while not self._stop.is_set():
                self.samples.append(lock_wait_sample())
                self._stop.wait(self.interval)
        except Exception as exc:  # 측정 보조 스레드라 실행 자체를 멈추지 않는다.
            self.error = repr(exc)
        finally:
            connection.close()

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join()


def _start_workers(run_dir, workers):
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8'}
    processes = []
    for worker_id in range(workers):
        log = open(run_dir / f'worker-{worker_id}.log', 'w', encoding='utf-8')
        process = subprocess.Popen(
            [
                sys.executable, '-m', 'benchmarks.worker_scaling', 'worker',
                '--run-dir', str(run_dir), '--worker-id', str(worker_id),
            ],
            cwd=SAI_DIR,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        processes.append((process, log))

    return processes


def _log_tail(run_dir, worker_id, lines=20):
    path = run_dir / f'worker-{worker_id}.log'
    if not path.exists():
        return ''

    return '\n'.join(path.read_text(encoding='utf-8', errors='replace').splitlines()[-lines:])


def _wait_ready(run_dir, processes):
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    pending = set(range(len(processes)))
    while pending:
        for worker_id in list(pending):
            process, _ = processes[worker_id]
            if (run_dir / f'ready-w{worker_id}').exists():
                pending.discard(worker_id)
            elif process.poll() is not None:
                raise RunError(
                    f'Worker {worker_id} 가 준비 전에 종료됐습니다 (exit={process.returncode})\n'
                    + _log_tail(run_dir, worker_id)
                )
        if time.monotonic() > deadline:
            raise RunError(f'Worker 준비 시간 초과: {sorted(pending)}')
        time.sleep(0.05)


def _wait_finished(processes, timeout):
    deadline = time.monotonic() + timeout
    for process, _ in processes:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise RunError(f'측정 시간 초과 ({timeout}s)') from exc


def _stop_workers(processes):
    for process, log in processes:
        if process.poll() is None:
            process.kill()
            process.wait()
        log.close()


def _read_jsonl(paths):
    events = []
    for path in paths:
        with open(path, encoding='utf-8') as file:
            events.extend(json.loads(line) for line in file if line.strip())

    return events


def _job_rows(origin):
    from sources.models import IngestionJob

    def seconds(value):
        return None if value is None else (value - origin).total_seconds()

    return [
        {
            'id': row['id'],
            'company': row['company_id'],
            'status': row['status'],
            'created': seconds(row['created_at']),
            'started': seconds(row['started_at']),
            'completed': seconds(row['completed_at']),
        }
        for row in IngestionJob.objects.order_by('id').values(
            'id', 'company_id', 'status', 'created_at', 'started_at', 'completed_at'
        )
    ]


def _relative_events(events, origin):
    base = origin.timestamp()
    for event in events:
        event['start'] -= base
        event['end'] -= base

    return events


def run_config(options, companies):
    return {
        'database': options.database,
        'scenario': options.scenario,
        'workers': options.workers,
        'companies_count': options.companies,
        'documents_per_company': options.documents,
        'stage_seconds': options.stage_seconds,
        'jitter': options.jitter,
        'error_rate': options.error_rate,
        'seed': options.seed,
        'idle_seconds': options.idle_seconds,
        'stop_after_idle': options.stop_after_idle,
        'gate_timeout_seconds': READY_TIMEOUT_SECONDS * 2,
        'companies': companies,
    }


# 측정 1회: 초기화 → 시드 → Worker N개 준비 → 동시에 시작 → 종료 대기 → 지표 계산.
def run_once(options, run_dir):
    from django.utils import timezone

    from sources.models import IngestionJob

    run_dir.mkdir(parents=True, exist_ok=False)
    reset_data()
    companies = seed(company_weights(options.scenario, options.companies), options.documents)
    config = run_config(options, companies)
    (run_dir / 'config.json').write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8'
    )

    processes = _start_workers(run_dir, options.workers)
    monitor = None
    try:
        _wait_ready(run_dir, processes)
        before = database_stats()
        # 대기 시간의 기준점을 모든 Worker 가 준비된 시각으로 맞춘다. 시드와 프로세스 기동 시간은 빼고 잰다.
        # DB now() 가 아니라 Worker 와 같은 호스트 시계를 쓴다. 컨테이너 시계가 어긋나도 구간이 틀어지지 않는다.
        origin = timezone.now()
        IngestionJob.objects.update(created_at=origin)
        monitor = LockMonitor().start()
        (run_dir / 'gate').write_text(origin.isoformat(), encoding='utf-8')
        _wait_finished(processes, options.timeout)
    finally:
        if monitor is not None:
            monitor.stop()
        _stop_workers(processes)

    time.sleep(STATS_SETTLE_SECONDS)
    after = database_stats()

    jobs = _job_rows(origin)
    events = _relative_events(_read_jsonl(sorted(run_dir.glob('events-w*.jsonl'))), origin)
    usages = [
        json.loads(path.read_text(encoding='utf-8'))
        for path in sorted(run_dir.glob('usage-w*.json'))
    ]
    exit_codes = [process.returncode for process, _ in processes]
    job_summary = job_metrics(jobs)

    return {
        'valid': job_summary['unfinished'] == 0 and all(code == 0 for code in exit_codes),
        'origin': origin.isoformat(),
        'run_dir': f'runs/{run_dir.name}',
        'jobs': job_summary,
        'workers': {**worker_metrics(events, usages, options.workers), 'exit_codes': exit_codes},
        'database': {
            'lock_wait': {**lock_wait_summary(monitor.samples), 'error': monitor.error},
            'commits': after['commits'] - before['commits'],
            'rollbacks': after['rollbacks'] - before['rollbacks'],
            'deadlocks': after['deadlocks'] - before['deadlocks'],
        },
    }


def run(options, report=print):
    use_bench_database(options.database)
    if ensure_database():
        report(f'벤치마크 DB 를 만들었습니다: {options.database}')
    migrate()

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    env = environment()
    name = f'{stamp}-{env["commit"] or "nocommit"}-{options.scenario}-w{options.workers}'
    output_dir = Path(options.output_dir)

    runs = []
    for repeat in range(1, options.repeat + 1):
        run_dir = output_dir / 'runs' / f'{name}-r{repeat}'
        result = run_once(options, run_dir)
        runs.append(result)
        jobs = result['jobs']
        report(
            f'[{repeat}/{options.repeat}] makespan={_fmt(jobs["makespan_seconds"])}s '
            f'throughput={_fmt(jobs["throughput_per_minute"], 1)}/min '
            f'wait_p95={_fmt(jobs["wait"]["p95"])}s valid={result["valid"]}'
        )

    valid_runs = [result for result in runs if result['valid']]
    output = {
        'scenario': options.scenario,
        'workers': options.workers,
        'repeat': options.repeat,
        'valid_runs': len(valid_runs),
        'environment': env,
        'config': {
            key: value for key, value in run_config(options, {}).items()
            if key not in {'companies', 'database', 'gate_timeout_seconds'}
        },
        # 반복 중 유효한 실행만으로 중앙값을 낸다.
        'summary': median_summary(valid_runs),
        'runs': runs,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f'{name}.json'
    path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    report(f'결과 저장: {path}')

    return output, path
