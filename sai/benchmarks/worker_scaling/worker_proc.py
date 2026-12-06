import json
import os
import sys
import threading
import time
from pathlib import Path

from .database import use_bench_database
from .fake_pipeline import EventLog, FakePipeline, patched_scheduler, patched_worker


GATE_POLL_SECONDS = 0.01
SCHEDULER_READY = 'ready-scheduler'
SCHEDULER_STOP = 'stop-scheduler'


def peak_memory_bytes():
    if sys.platform == 'win32':
        return _windows_peak_working_set()

    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux 는 KB, macOS 는 byte 단위로 돌려준다.
    return peak if sys.platform == 'darwin' else peak * 1024


# Windows 에는 resource 모듈이 없다. 프로세스 최대 Working Set 을 같은 의미로 쓴다.
def _windows_peak_working_set():
    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ('cb', wintypes.DWORD),
            ('PageFaultCount', wintypes.DWORD),
            ('PeakWorkingSetSize', ctypes.c_size_t),
            ('WorkingSetSize', ctypes.c_size_t),
            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
            ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
            ('PagefileUsage', ctypes.c_size_t),
            ('PeakPagefileUsage', ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD,
    ]
    kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not kernel32.K32GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    ):
        return None

    return counters.PeakWorkingSetSize


def _wait_for(path, timeout):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f'시작 신호를 받지 못했습니다: {path}')
        time.sleep(GATE_POLL_SECONDS)


# Worker 는 배포의 다중 Worker 구성과 같은 명령을 돈다. 주기 작업은 W3 에서만 별도 스케줄러 프로세스가 돈다.
def worker_command(config, worker_id):
    return [
        'run_jobs', '--no-schedule',
        '--worker-id', str(worker_id),
        '--interval', str(config['idle_seconds']),
        '--stop-after-idle', str(config['stop_after_idle']),
    ]


def _read_config(run_dir):
    return json.loads((run_dir / 'config.json').read_text(encoding='utf-8'))


# Worker 하나. 준비가 끝나면 ready 파일을 남기고, 모든 Worker 가 준비될 때까지 gate 파일을 기다렸다가
# 실제 run_jobs --no-schedule 을 돈다. 큐가 비고 stop_after_idle 바퀴를 쉬면 스스로 끝난다.
def run_worker(run_dir, worker_id):
    run_dir = Path(run_dir)
    config = _read_config(run_dir)
    use_bench_database(config['database'])

    from django.core.management import call_command
    from django.db import connection

    # 연결 수립 시간은 측정 구간에서 뺀다.
    connection.ensure_connection()

    log = EventLog(run_dir / f'events-w{worker_id}.jsonl')
    pipeline = FakePipeline(config, worker_id, log)
    try:
        with patched_worker(pipeline, log, worker_id, lease=config.get('lease')):
            (run_dir / f'ready-w{worker_id}').write_text(str(os.getpid()), encoding='utf-8')
            _wait_for(run_dir / 'gate', config['gate_timeout_seconds'])

            cpu_start = time.process_time()
            start = time.time()
            call_command(*worker_command(config, worker_id))
            end = time.time()
            cpu_seconds = time.process_time() - cpu_start
    finally:
        log.close()
        connection.close()

    usage = {
        'worker': worker_id,
        'pid': os.getpid(),
        'start': start,
        'end': end,
        'cpu_seconds': cpu_seconds,
        'peak_memory_bytes': peak_memory_bytes(),
    }
    (run_dir / f'usage-w{worker_id}.json').write_text(json.dumps(usage), encoding='utf-8')


# stop 파일이 생기면 event 를 세운다. 스케줄러는 주기 사이에 이 event 를 기다리므로 바로 끝난다.
def _stop_when_file_appears(path, event):
    def watch():
        while not path.exists():
            time.sleep(GATE_POLL_SECONDS * 10)
        event.set()

    threading.Thread(target=watch, daemon=True).start()


# W3 의 스케줄러 하나. Worker 와 함께 gate 를 기다렸다가 실제 schedule_forever(run_scheduler 의 루프)를 돈다.
# runner 가 모든 Worker 가 끝난 뒤 stop 파일을 만들면 끝난다.
def run_scheduler(run_dir):
    run_dir = Path(run_dir)
    config = _read_config(run_dir)
    use_bench_database(config['database'])

    from django.db import connection

    from sources import worker

    connection.ensure_connection()

    log = EventLog(run_dir / 'events-scheduler.jsonl')
    stop = threading.Event()
    try:
        with patched_scheduler(log, tuple(config['reaper'])):
            (run_dir / SCHEDULER_READY).write_text(str(os.getpid()), encoding='utf-8')
            _wait_for(run_dir / 'gate', config['gate_timeout_seconds'])
            _stop_when_file_appears(run_dir / SCHEDULER_STOP, stop)
            worker.schedule_forever(stop=stop)
    finally:
        log.close()
        connection.close()
