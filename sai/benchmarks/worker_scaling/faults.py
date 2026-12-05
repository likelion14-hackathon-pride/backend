import json
import os
import signal
import sys
import threading
import time


POLL_SECONDS = 0.05

# Windows OpenProcess 권한. 프로세스 일시 정지·재개에 필요하다.
PROCESS_SUSPEND_RESUME = 0x0800


def _nt_process_call(name, pid):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll = ctypes.WinDLL('ntdll')
    call = getattr(ntdll, name)
    call.argtypes = [wintypes.HANDLE]
    call.restype = ctypes.c_long

    handle = kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = call(handle)
        if status != 0:
            raise OSError(f'{name} 실패 status={status & 0xFFFFFFFF:#x}')
    finally:
        kernel32.CloseHandle(handle)


# Popen 으로 띄운 프로세스가 Worker 인터프리터라는 보장이 없다. Windows venv 의 python.exe 는 실제 인터프리터를
# 자식으로 띄우는 런처라서 런처를 멈춰도 Worker 는 계속 돈다. Worker 가 준비 파일에 남긴 자기 pid 를 쓴다.
def worker_pid(run_dir, worker_id):
    return int((run_dir / f'ready-w{worker_id}').read_text(encoding='utf-8'))


# Windows 에는 SIGSTOP 이 없다. 같은 효과를 내는 NtSuspendProcess 를 쓴다.
def suspend(pid):
    if sys.platform == 'win32':
        _nt_process_call('NtSuspendProcess', pid)
    else:
        os.kill(pid, signal.SIGSTOP)


def resume(pid):
    if sys.platform == 'win32':
        _nt_process_call('NtResumeProcess', pid)
    else:
        os.kill(pid, signal.SIGCONT)


# Windows 의 os.kill 은 TerminateProcess 를 부른다. POSIX 는 SIGKILL. 어느 쪽이든 종료 처리 코드가 전혀 돌지 않는다.
def terminate(pid):
    os.kill(pid, signal.SIGTERM if sys.platform == 'win32' else signal.SIGKILL)


def _read_events(run_dir):
    events = []
    for path in sorted(run_dir.glob('events-w*.jsonl')):
        with open(path, encoding='utf-8') as file:
            for line in file:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    # Worker 가 쓰는 중인 마지막 줄
                    continue

    return events


class FaultInjector:
    """W3 장애. 대상 회사의 Job 이 시작되면 after 초 뒤 그 Job 을 돌리는 Worker 를 강제 종료(kill)하거나
    pause_seconds 동안 멈췄다가(pause) 다시 돌린다. long 은 장애를 넣지 않는다(긴 Job 만으로 재현)."""

    def __init__(self, kind, run_dir, target_company, after, pause_seconds, timeout):
        self.kind = kind
        self.run_dir = run_dir
        self.target_company = target_company
        self.after = after
        self.pause_seconds = pause_seconds
        self.timeout = timeout
        self.record = None
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

        return self

    def stop(self):
        self._stop.set()
        self._thread.join()

    def _find_target(self):
        deadline = time.monotonic() + self.timeout
        while not self._stop.is_set() and time.monotonic() < deadline:
            for event in _read_events(self.run_dir):
                if event.get('type') == 'job_start' and event['company'] == self.target_company:
                    return event
            self._stop.wait(POLL_SECONDS)

        return None

    def _run(self):
        try:
            if self.kind == 'long':
                return
            target = self._find_target()
            if target is None:
                self.error = '대상 Job 이 시작되지 않았습니다'
                return
            if self._stop.wait(self.after):
                return

            pid = worker_pid(self.run_dir, target['worker'])
            record = {
                'kind': self.kind,
                'worker': target['worker'],
                'pid': pid,
                'job': target['job'],
                'company': target['company'],
            }
            if self.kind == 'kill':
                record['at'] = time.time()
                terminate(pid)
                self.record = record
                return

            record['at'] = time.time()
            suspend(pid)
            self.record = record
            try:
                self._stop.wait(self.pause_seconds)
            finally:
                # 멈춘 채로 두면 Worker 가 끝나지 않아 측정이 시간 초과로 끝난다.
                resume(pid)
                record['resumed_at'] = time.time()
        except Exception as exc:  # 측정 보조 스레드라 실행 자체를 멈추지 않는다. 결과에서 무효로 처리한다.
            self.error = repr(exc)
