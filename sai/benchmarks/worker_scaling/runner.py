import json
import math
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
from .faults import FaultInjector
from .load import LoadGenerator
from .metrics import (
    claim_retries,
    container_summary,
    duplicate_processing,
    fault_metrics,
    job_metrics,
    lock_wait_summary,
    median_summary,
    parse_container_stats,
    request_summary,
    worker_metrics,
)
from .seed import (
    DEFAULT_COMPANIES,
    FAULT_SCENARIOS,
    company_weights,
    fault_target_factor,
    seed,
    seed_two_sources,
)
from .worker_proc import SCHEDULER_READY, SCHEDULER_STOP


SAI_DIR = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = SAI_DIR / 'benchmarks' / 'results' / 'worker_scaling'

READY_TIMEOUT_SECONDS = 120
LOCK_SAMPLE_SECONDS = 0.2
# docker stats 한 번이 CPU 사용률을 재느라 1초 남짓 걸린다. 실제 샘플 간격은 약 2초다.
CONTAINER_SAMPLE_SECONDS = 1.0
CONTAINER_STATS_TIMEOUT_SECONDS = 15
# Worker 가 끝난 뒤 pg_stat_database 통계가 반영될 때까지 잠깐 기다린다.
STATS_SETTLE_SECONDS = 1.0
# 스케줄러는 stop 파일을 보면 진행 중인 한 바퀴만 마치고 끝난다.
SCHEDULER_STOP_TIMEOUT_SECONDS = 30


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


def container_stats(container):
    output = subprocess.run(
        ['docker', 'stats', '--no-stream', '--format', '{{json .}}', container],
        capture_output=True, text=True, encoding='utf-8', check=True,
        timeout=CONTAINER_STATS_TIMEOUT_SECONDS,
    ).stdout

    return parse_container_stats(output.strip())


# PostgreSQL 컨테이너의 CPU·메모리. 실패하면(docker 없음, 이름 틀림) 샘플링만 멈추고 측정은 계속한다.
class ContainerMonitor:
    def __init__(self, container, interval=CONTAINER_SAMPLE_SECONDS, sample=container_stats):
        self.container = container
        self.interval = interval
        self.sample = sample
        self.samples = []
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.samples.append(self.sample(self.container))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                self.error = repr(exc)
                return
            self._stop.wait(self.interval)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(CONTAINER_STATS_TIMEOUT_SECONDS + 1)

    def summary(self):
        return {'name': self.container, **container_summary(self.samples), 'error': self.error}


def _spawn(run_dir, log_name, args):
    env = {**os.environ, 'PYTHONIOENCODING': 'utf-8'}
    log = open(run_dir / log_name, 'w', encoding='utf-8')
    process = subprocess.Popen(
        [sys.executable, '-m', 'benchmarks.worker_scaling', *args, '--run-dir', str(run_dir)],
        cwd=SAI_DIR,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )

    return process, log


def _start_workers(run_dir, workers):
    return [
        _spawn(run_dir, f'worker-{worker_id}.log', ['worker', '--worker-id', str(worker_id)])
        for worker_id in range(workers)
    ]


# 배포의 다중 Worker 구성처럼 주기 작업은 Worker 가 아니라 스케줄러 프로세스 하나가 돈다.
# 주기 작업이 필요한 W3(reaper)에서만 띄운다. W1·W2 는 예전에도 주기 작업을 껐다.
def _start_scheduler(run_dir):
    return _spawn(run_dir, 'scheduler.log', ['scheduler'])


# 모든 Worker 가 끝난 뒤 멈춘다. 끝나지 않으면 강제로 끝내고 None 을 돌려준다.
def _stop_scheduler(run_dir, scheduler):
    process, _ = scheduler
    (run_dir / SCHEDULER_STOP).write_text('', encoding='utf-8')
    try:
        return process.wait(timeout=SCHEDULER_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        return None


def _read_log(run_dir, log_name):
    path = run_dir / log_name
    if not path.exists():
        return ''

    return path.read_text(encoding='utf-8', errors='replace')


def _log_tail(run_dir, log_name, lines=20):
    return '\n'.join(_read_log(run_dir, log_name).splitlines()[-lines:])


def _wait_ready(run_dir, processes, scheduler=None):
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    # (이름, 프로세스, 준비 파일, 로그 파일)
    pending = {
        (f'Worker {worker_id}', process, f'ready-w{worker_id}', f'worker-{worker_id}.log')
        for worker_id, (process, _) in enumerate(processes)
    }
    if scheduler is not None:
        pending.add(('스케줄러', scheduler[0], SCHEDULER_READY, 'scheduler.log'))
    while pending:
        for name, process, ready, log_name in list(pending):
            if (run_dir / ready).exists():
                pending.discard((name, process, ready, log_name))
            elif process.poll() is not None:
                raise RunError(
                    f'{name} 가 준비 전에 종료됐습니다 (exit={process.returncode})\n'
                    + _log_tail(run_dir, log_name)
                )
        if time.monotonic() > deadline:
            raise RunError(f'준비 시간 초과: {sorted(name for name, *_ in pending)}')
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
            'connection': row['connection_id'],
            'kind': row['kind'],
            'status': row['status'],
            'created': seconds(row['created_at']),
            'started': seconds(row['started_at']),
            'completed': seconds(row['completed_at']),
            # claim 에서 lease 를 받았는가. lease 가 생기기 전 코드로 잰 결과에는 이 값이 없다.
            'leased': row['lease_token'] is not None,
        }
        for row in IngestionJob.objects.order_by('id').values(
            'id', 'company_id', 'connection_id', 'kind', 'status',
            'created_at', 'started_at', 'completed_at', 'lease_token',
        )
    ]


TIME_KEYS = ('start', 'end', 'time', 't', 'at', 'resumed_at')


# 호스트 시각(epoch 초)을 측정 시작부터의 초로 바꾼다.
def _relative(records, origin):
    base = origin.timestamp()
    for record in records:
        for key in TIME_KEYS:
            if record.get(key) is not None:
                record[key] -= base

    return records


def job_seconds(stage_seconds):
    return sum(stage_seconds.values())


# 시나리오에 따라 정해지는 값을 채운다. 명령행에서 준 값이 있으면 그대로 쓴다.
def prepare(options):
    fault = FAULT_SCENARIOS.get(options.scenario)
    options.fault = fault
    options.companies = options.companies or DEFAULT_COMPANIES[options.scenario]
    options.pause_seconds = options.pause_seconds or 2 * options.stale_seconds
    options.target_factor = (
        fault_target_factor(fault, options.stale_seconds, job_seconds(options.stage_seconds))
        if fault else None
    )

    idle = max(options.idle_seconds, 0.01)
    rounds = options.stop_after_idle
    if options.scenario == 'W2':
        # 주기 요청 사이에 큐가 잠깐 비어도 Worker 가 끝나면 안 된다.
        rounds = max(rounds, math.ceil(2 * options.interval / idle))
    if fault:
        # 살아남은 Worker 가 STALE 을 넘긴 Job 을 reaper 로 정리할 때까지 쉬면서 기다려야 한다.
        rounds = max(rounds, math.ceil((options.stale_seconds + 2 * options.schedule_seconds) / idle))
    options.effective_stop_after_idle = rounds

    return options


def run_config(options, companies):
    config = {
        'database': options.database,
        'scenario': options.scenario,
        'workers': options.workers,
        'companies_count': options.companies,
        'documents_per_company': options.documents,
        'stage_seconds': options.stage_seconds,
        'collect_seconds': options.collect_seconds,
        'jitter': options.jitter,
        'error_rate': options.error_rate,
        'seed': options.seed,
        'idle_seconds': options.idle_seconds,
        'stop_after_idle': options.effective_stop_after_idle,
        'db_container': getattr(options, 'db_container', None),
        'gate_timeout_seconds': READY_TIMEOUT_SECONDS * 2,
        'companies': companies,
    }
    if options.scenario == 'W2':
        config['load'] = {
            'burst_per_company': options.burst,
            'clients': options.clients,
            'interval_seconds': options.interval,
            'rounds': options.rounds,
        }
    if options.fault:
        # 스케줄러는 이 값으로 reaper 를 켜고 STALE_AFTER·SCHEDULE_EVERY 를 줄인다.
        config['reaper'] = [options.stale_seconds, options.schedule_seconds]
        # Worker 는 같은 시간을 lease 로 쓴다. 개선 전(STALE_AFTER)과 개선 후(lease 만료)의 기준 시간을 맞춘다.
        config['lease'] = [options.stale_seconds, options.heartbeat_seconds]
        config['fault'] = {
            'kind': options.fault,
            'target_factor': options.target_factor,
            'after_seconds': options.fault_after,
            'pause_seconds': options.pause_seconds if options.fault == 'pause' else None,
        }

    return config


def _seed(options):
    if options.scenario == 'W2':
        return seed_two_sources(options.companies, options.documents)

    weights = company_weights(options.scenario, options.companies, options.target_factor)

    return seed(weights, options.documents)


def _write_jsonl(path, records):
    with open(path, 'w', encoding='utf-8') as file:
        for record in records:
            file.write(json.dumps(record, ensure_ascii=False) + '\n')


# 측정 1회: 초기화 → 시드 → Worker N개 준비 → 동시에 시작 → (W2 요청 부하, W3 장애) → 종료 대기 → 지표 계산.
def run_once(options, run_dir):
    from django.utils import timezone

    from sources.models import IngestionJob

    run_dir.mkdir(parents=True, exist_ok=False)
    reset_data()
    companies = _seed(options)
    config = run_config(options, companies)
    (run_dir / 'config.json').write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8'
    )

    processes = _start_workers(run_dir, options.workers)
    scheduler = _start_scheduler(run_dir) if 'reaper' in config else None
    scheduler_exit = None
    monitor = container = load = injector = None
    try:
        _wait_ready(run_dir, processes, scheduler)
        before = database_stats()
        # 대기 시간의 기준점을 모든 Worker 가 준비된 시각으로 맞춘다. 시드와 프로세스 기동 시간은 빼고 잰다.
        # DB now() 가 아니라 Worker 와 같은 호스트 시계를 쓴다. 컨테이너 시계가 어긋나도 구간이 틀어지지 않는다.
        if options.scenario == 'W2':
            load = LoadGenerator(
                companies, options.burst, options.clients, options.interval, options.rounds
            )
        origin = timezone.now()
        IngestionJob.objects.update(created_at=origin)
        monitor = LockMonitor().start()
        if getattr(options, 'db_container', None):
            container = ContainerMonitor(options.db_container).start()
        (run_dir / 'gate').write_text(origin.isoformat(), encoding='utf-8')
        if load is not None:
            load.start()
        if options.fault:
            # 첫 번째 회사(가장 먼저 claim 되는 Job)가 장애 대상이다.
            injector = FaultInjector(
                options.fault, run_dir, int(next(iter(companies))),
                options.fault_after, options.pause_seconds, READY_TIMEOUT_SECONDS,
            ).start()
        _wait_finished(processes, options.timeout)
        if scheduler is not None:
            scheduler_exit = _stop_scheduler(run_dir, scheduler)
    finally:
        if load is not None and not load.join(options.timeout):
            load.error = load.error or '요청 부하가 끝나지 않았습니다'
        if injector is not None:
            injector.stop()
        if monitor is not None:
            monitor.stop()
        if container is not None:
            container.stop()
        _stop_workers(processes + ([scheduler] if scheduler is not None else []))

    time.sleep(STATS_SETTLE_SECONDS)
    after = database_stats()

    jobs = _job_rows(origin)
    # 원시 Job 시각. 지표를 나중에 다른 정의로 다시 계산할 수 있게 남긴다.
    _write_jsonl(run_dir / 'jobs.jsonl', jobs)
    # Worker 기록(events-w*)과 스케줄러의 reaper 기록(events-scheduler)
    events = _relative(_read_jsonl(sorted(run_dir.glob('events-*.jsonl'))), origin)
    usages = [
        json.loads(path.read_text(encoding='utf-8'))
        for path in sorted(run_dir.glob('usage-w*.json'))
    ]
    exit_codes = [process.returncode for process, _ in processes]
    job_summary = job_metrics(jobs)
    logs = [_read_log(run_dir, f'worker-{worker_id}.log') for worker_id in range(options.workers)]

    result = {
        'origin': origin.isoformat(),
        'run_dir': f'runs/{run_dir.name}',
        'jobs': job_summary,
        'processing': duplicate_processing(events),
        'workers': {
            **worker_metrics(events, usages, options.workers),
            'exit_codes': exit_codes,
            'claim_retries': claim_retries(logs),
        },
        'database': {
            'lock_wait': {**lock_wait_summary(monitor.samples), 'error': monitor.error},
            'commits': after['commits'] - before['commits'],
            'rollbacks': after['rollbacks'] - before['rollbacks'],
            'deadlocks': after['deadlocks'] - before['deadlocks'],
            'container': container.summary() if container is not None else None,
        },
    }
    problems = []
    killed = set()
    if load is not None:
        records = _relative(load.records, origin)
        _write_jsonl(run_dir / 'requests.jsonl', records)
        result['requests'] = {**request_summary(records), 'error': load.error}
        if load.error:
            problems.append(f'요청 부하: {load.error}')
    if injector is not None:
        fault = _relative([dict(injector.record)], origin)[0] if injector.record else None
        result['faults'] = {
            **fault_metrics(jobs, events, fault, options.stale_seconds),
            'error': injector.error,
        }
        if injector.error or (options.fault != 'long' and fault is None):
            problems.append(f'장애 주입: {injector.error or "실행되지 않음"}')
        elif fault and not result['faults']['applied']:
            problems.append('장애 주입: 대상 Worker 가 멈추거나 종료되지 않음')
        if fault and fault['kind'] == 'kill':
            killed.add(fault['worker'])

    if job_summary['unfinished']:
        problems.append(f'끝나지 않은 Job {job_summary["unfinished"]}개')
    bad_exits = [
        code for worker, code in enumerate(exit_codes) if worker not in killed and code != 0
    ]
    if bad_exits:
        problems.append(f'Worker 비정상 종료 {bad_exits}')
    if scheduler is not None:
        result['scheduler'] = {'exit_code': scheduler_exit}
        if scheduler_exit != 0:
            problems.append(f'스케줄러 비정상 종료 (exit={scheduler_exit})')
    result['valid'] = not problems
    result['problems'] = problems

    return result


def run(options, report=print):
    prepare(options)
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
        line = (
            f'[{repeat}/{options.repeat}] jobs={jobs["total"]} '
            f'makespan={_fmt(jobs["makespan_seconds"])}s '
            f'throughput={_fmt(jobs["throughput_per_minute"], 1)}/min '
            f'wait_p95={_fmt(jobs["wait"]["p95"])}s '
            f'overlap={jobs["same_company_overlap"]["pairs"]} valid={result["valid"]}'
        )
        if 'faults' in result:
            faults = result['faults']
            line += (
                f' reaped={faults["reaped"]} finished_after_reap={faults["finished_after_reap"]}'
                f' overwritten={faults["overwritten"]} fenced={faults["fenced"]}'
                f' stuck={_fmt(faults["stuck_seconds"])}s'
            )
        if result['problems']:
            line += f' problems={result["problems"]}'
        report(line)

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
