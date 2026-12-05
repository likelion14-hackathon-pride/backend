import json
import os
import sys
import time
from pathlib import Path

from .database import use_bench_database
from .fake_pipeline import EventLog, FakePipeline, patched_worker


GATE_POLL_SECONDS = 0.01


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


# Worker 하나. 준비가 끝나면 ready 파일을 남기고, 모든 Worker 가 준비될 때까지 gate 파일을 기다렸다가
# 실제 work_forever 를 돈다. 큐가 비고 stop_after_idle 바퀴를 쉬면 스스로 끝난다.
def run_worker(run_dir, worker_id):
    run_dir = Path(run_dir)
    config = json.loads((run_dir / 'config.json').read_text(encoding='utf-8'))
    use_bench_database(config['database'])

    from django.db import connection

    from sources import worker

    # 연결 수립 시간은 측정 구간에서 뺀다.
    connection.ensure_connection()

    log = EventLog(run_dir / f'events-w{worker_id}.jsonl')
    pipeline = FakePipeline(config, worker_id, log)
    reaper = config.get('reaper')
    try:
        with patched_worker(pipeline, log, worker_id, tuple(reaper) if reaper else None):
            (run_dir / f'ready-w{worker_id}').write_text(str(os.getpid()), encoding='utf-8')
            _wait_for(run_dir / 'gate', config['gate_timeout_seconds'])

            cpu_start = time.process_time()
            start = time.time()
            worker.work_forever(
                idle_seconds=config['idle_seconds'],
                stop_after_idle=config['stop_after_idle'],
            )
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
