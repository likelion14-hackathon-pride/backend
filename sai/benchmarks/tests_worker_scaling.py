import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .worker_scaling.database import BenchDatabaseError, check_bench_name
from .worker_scaling.fake_pipeline import (
    COLLECT_STAGE,
    DEFAULT_STAGE_SECONDS,
    INJECTED_ERROR,
    SCHEDULER,
    STAGES,
    FakePipeline,
    MemoryLog,
    patched_scheduler,
    patched_worker,
    stage_delay,
    stage_fails,
)
from .worker_scaling.faults import resume, suspend, terminate, worker_pid
from .worker_scaling.load import _github_push, _post_collect
from .worker_scaling.metrics import (
    company_overlap,
    describe,
    duplicate_processing,
    fault_applied,
    fault_metrics,
    job_metrics,
    lock_wait_summary,
    median_summary,
    percentile,
    queued_duplicates,
    request_summary,
    scaling,
    worker_metrics,
)
from .worker_scaling.report import markdown_table
from .worker_scaling.seed import (
    FAULT_TARGET_FACTOR,
    SKEW_FACTOR,
    company_weights,
    fault_target_factor,
    seed,
    seed_two_sources,
)
from .worker_scaling.worker_proc import worker_command


def job(company, started, completed, status='SUCCEEDED', created=0.0, job_id=None):
    return {
        'id': job_id,
        'company': company,
        'status': status,
        'created': created,
        'started': started,
        'completed': completed,
    }


class PercentileTests(unittest.TestCase):
    def test_linear_interpolation(self):
        values = list(range(1, 11))

        self.assertEqual(percentile(values, 50), 5.5)
        self.assertAlmostEqual(percentile(values, 95), 9.55)
        self.assertEqual(percentile(values, 0), 1.0)
        self.assertEqual(percentile(values, 100), 10.0)

    def test_order_does_not_matter(self):
        self.assertEqual(percentile([3, 1, 2], 50), 2.0)

    def test_single_and_empty(self):
        self.assertEqual(percentile([7], 95), 7.0)
        self.assertIsNone(percentile([], 50))

    def test_describe_skips_missing_values(self):
        result = describe([1.0, None, 3.0])

        self.assertEqual(result['count'], 2)
        self.assertEqual(result['mean'], 2.0)
        self.assertEqual(result['max'], 3.0)

    def test_describe_empty(self):
        self.assertEqual(describe([])['count'], 0)
        self.assertIsNone(describe([])['p95'])


class JobMetricsTests(unittest.TestCase):
    def test_wait_run_makespan_throughput(self):
        jobs = [job(1, 0.0, 2.0), job(2, 2.0, 4.0), job(3, 4.0, 6.0)]

        result = job_metrics(jobs)

        self.assertEqual(result['wait']['mean'], 2.0)
        self.assertEqual(result['wait']['max'], 4.0)
        self.assertEqual(result['run']['mean'], 2.0)
        self.assertEqual(result['makespan_seconds'], 6.0)
        self.assertEqual(result['throughput_per_minute'], 30.0)
        self.assertEqual(result['unfinished'], 0)

    def test_unfinished_jobs_are_counted_not_measured(self):
        jobs = [job(1, 0.0, 2.0), job(2, 1.0, None, status='RUNNING'), job(3, None, None, status='QUEUED')]

        result = job_metrics(jobs)

        self.assertEqual(result['finished'], 1)
        self.assertEqual(result['unfinished'], 2)
        self.assertEqual(result['run']['count'], 1)
        # RUNNING Job 도 이미 집혔으므로 대기 시간에는 들어간다.
        self.assertEqual(result['wait']['count'], 2)
        self.assertEqual(result['makespan_seconds'], 2.0)

    def test_failure_and_partial_rates(self):
        jobs = [
            job(1, 0.0, 1.0, status='FAILED'),
            job(2, 0.0, 1.0, status='PARTIAL'),
            job(3, 0.0, 1.0),
            job(4, 0.0, 1.0),
        ]

        result = job_metrics(jobs)

        self.assertEqual(result['failure_rate'], 0.25)
        self.assertEqual(result['partial_rate'], 0.25)
        self.assertEqual(result['status_counts'], {'FAILED': 1, 'PARTIAL': 1, 'SUCCEEDED': 2})

    def test_no_finished_job(self):
        result = job_metrics([job(1, None, None, status='QUEUED')])

        self.assertIsNone(result['makespan_seconds'])
        self.assertIsNone(result['throughput_per_minute'])

    def test_empty(self):
        result = job_metrics([])

        self.assertEqual(result['total'], 0)
        self.assertIsNone(result['failure_rate'])


class CompanyOverlapTests(unittest.TestCase):
    def test_same_company_overlap(self):
        result = company_overlap([job(1, 0.0, 3.0), job(1, 2.0, 5.0)])

        self.assertEqual(result, {'pairs': 1, 'seconds': 1.0, 'companies': 1})

    def test_touching_intervals_do_not_overlap(self):
        result = company_overlap([job(1, 0.0, 2.0), job(1, 2.0, 4.0)])

        self.assertEqual(result['pairs'], 0)

    def test_different_companies_do_not_count(self):
        result = company_overlap([job(1, 0.0, 3.0), job(2, 1.0, 4.0)])

        self.assertEqual(result['pairs'], 0)

    def test_counts_every_pair(self):
        result = company_overlap([job(1, 0.0, 10.0), job(1, 1.0, 2.0), job(1, 3.0, 4.0)])

        self.assertEqual(result['pairs'], 2)
        self.assertEqual(result['seconds'], 2.0)

    def test_unfinished_jobs_are_skipped(self):
        result = company_overlap([job(1, 0.0, 3.0), job(1, 1.0, None, status='RUNNING')])

        self.assertEqual(result['pairs'], 0)


def queued(company, created, started, connection=10, kind='COLLECT'):
    return {
        **job(company, started, None if started is None else started + 1.0, created=created),
        'connection': connection,
        'kind': kind,
    }


class QueuedDuplicatesTests(unittest.TestCase):
    def test_counts_queued_jobs_waiting_at_the_same_time(self):
        result = queued_duplicates([
            queued(1, 0.0, 5.0), queued(1, 1.0, 6.0), queued(1, 2.0, 3.0),
        ])

        self.assertEqual(result['max_queued'], 3)
        self.assertEqual(result['keys_with_extra'], 1)
        self.assertEqual(result['jobs_per_key_max'], 3)

    def test_next_job_queued_after_start_is_not_a_duplicate(self):
        result = queued_duplicates([queued(1, 0.0, 2.0), queued(1, 2.0, 4.0)])

        self.assertEqual(result['max_queued'], 1)
        self.assertEqual(result['keys_with_extra'], 0)

    def test_connection_and_kind_are_separate_targets(self):
        result = queued_duplicates([
            queued(1, 0.0, 5.0, connection=10),
            queued(1, 0.0, 5.0, connection=11),
            queued(1, 0.0, 5.0, connection=10, kind='PROCESS'),
        ])

        self.assertEqual((result['keys'], result['max_queued']), (3, 1))

    def test_job_that_never_started_stays_queued(self):
        result = queued_duplicates([queued(1, 0.0, None), queued(1, 10.0, 11.0)])

        self.assertEqual(result['max_queued'], 2)


class DuplicateProcessingTests(unittest.TestCase):
    def test_counts_documents_classified_more_than_once(self):
        events = [
            {'type': 'stage', 'stage': 'classify', 'documents': [1, 2, 3]},
            {'type': 'stage', 'stage': 'classify', 'documents': [2, 3]},
            {'type': 'stage', 'stage': 'classify', 'documents': [3]},
            {'type': 'stage', 'stage': 'draft'},
            {'type': 'job', 'documents': [1]},
        ]

        self.assertEqual(
            duplicate_processing(events),
            {'documents': 3, 'duplicate_documents': 2, 'extra_processings': 3},
        )

    def test_failed_classification_is_a_retry_not_a_duplicate(self):
        events = [
            {'type': 'stage', 'stage': 'classify', 'documents': [1], 'failed': True},
            {'type': 'stage', 'stage': 'classify', 'documents': [1]},
        ]

        self.assertEqual(duplicate_processing(events)['extra_processings'], 0)

    def test_request_summary(self):
        records = [
            {'path': 'api_slack', 'job': 1},
            {'path': 'api_slack', 'job': 2},
            {'path': 'webhook_github', 'job': 1},
            {'path': 'api_github', 'job': None, 'error': 'boom'},
        ]

        self.assertEqual(request_summary(records), {
            'total': 4,
            'by_path': {'api_github': 1, 'api_slack': 2, 'webhook_github': 1},
            'errors': 1,
            'distinct_jobs': 2,
        })


class FaultMetricsTests(unittest.TestCase):
    def test_live_worker_overwrites_a_reaped_job(self):
        jobs = [job(1, 0.0, 30.0, job_id=7)]
        events = [
            {'type': 'reap', 'job': 7, 'time': 12.0},
            {'type': 'job', 'job': 7, 'start': 0.0, 'end': 30.0},
        ]

        result = fault_metrics(jobs, events, None, stale_seconds=10.0)

        self.assertEqual(
            (result['reaped'], result['finished_after_reap'], result['overwritten']), (1, 1, 1)
        )
        self.assertEqual(result['reap_delay_seconds'], 2.0)
        self.assertIsNone(result['stuck_seconds'])

    def test_killed_worker_job_stays_running_until_reaped(self):
        jobs = [job(1, 0.0, 15.0, status='FAILED', job_id=7)]
        events = [{'type': 'reap', 'job': 7, 'time': 15.0}]
        fault = {'kind': 'kill', 'worker': 0, 'job': 7, 'at': 1.0}

        result = fault_metrics(jobs, events, fault, stale_seconds=10.0)

        self.assertEqual((result['finished_after_reap'], result['overwritten']), (0, 0))
        self.assertEqual(result['stuck_seconds'], 14.0)
        self.assertEqual(result['reap_delay_seconds'], 5.0)

    # lease 가 있는 Job 은 마지막 연장 뒤 LEASE 가 지나야 정리할 수 있다. 정리 뒤의 연장 시도(0행)는 세지 않는다.
    def test_leased_job_is_reapable_a_lease_after_its_last_renewal(self):
        jobs = [{**job(1, 0.0, 14.5, status='FAILED', job_id=7), 'leased': True}]
        events = [
            {'type': 'heartbeat', 'job': 7, 'time': 2.0, 'renewed': True},
            {'type': 'heartbeat', 'job': 7, 'time': 4.0, 'renewed': True},
            {'type': 'reap', 'job': 7, 'time': 14.5},
            {'type': 'heartbeat', 'job': 7, 'time': 16.0, 'renewed': False},
            {'type': 'fenced', 'job': 7, 'time': 16.1},
            {'type': 'job', 'job': 7, 'start': 0.0, 'end': 16.1},
        ]

        result = fault_metrics(jobs, events, None, stale_seconds=10.0)

        self.assertEqual(result['reap_delay_seconds'], 0.5)
        self.assertEqual(
            (result['finished_after_reap'], result['overwritten'], result['fenced'], result['heartbeats']),
            (1, 0, 1, 2),
        )

    # 첫 연장 전에 죽었으면 claim 시각부터 LEASE 를 잰다.
    def test_leased_job_killed_before_its_first_renewal(self):
        jobs = [{**job(1, 1.0, 12.0, status='FAILED', job_id=7), 'leased': True}]
        events = [{'type': 'reap', 'job': 7, 'time': 12.0}]
        fault = {'kind': 'kill', 'worker': 0, 'job': 7, 'at': 2.0}

        result = fault_metrics(jobs, events, fault, stale_seconds=10.0)

        self.assertEqual((result['reap_delay_seconds'], result['stuck_seconds']), (1.0, 10.0))

    def test_nothing_reaped(self):
        result = fault_metrics([job(1, 0.0, 1.0, job_id=1)], [], None, stale_seconds=10.0)

        self.assertEqual((result['reaped'], result['reap_delay_seconds']), (0, None))
        self.assertIsNone(result['applied'])

    def test_kill_is_applied_only_if_the_target_job_never_finishes(self):
        fault = {'kind': 'kill', 'worker': 1, 'job': 7, 'at': 1.0}
        other_worker = {'type': 'job', 'worker': 0, 'job': 7, 'start': 20.0, 'end': 22.0}
        same_worker = {'type': 'job', 'worker': 1, 'job': 7, 'start': 0.0, 'end': 2.0}

        self.assertTrue(fault_applied(fault, [other_worker]))
        self.assertFalse(fault_applied(fault, [same_worker]))

    def test_pause_is_applied_only_if_the_target_job_ends_after_resume(self):
        fault = {'kind': 'pause', 'worker': 1, 'job': 7, 'at': 1.0, 'resumed_at': 21.0}

        def ended_at(end):
            return [{'type': 'job', 'worker': 1, 'job': 7, 'start': 0.0, 'end': end}]

        self.assertTrue(fault_applied(fault, ended_at(30.0)))
        # 멈춘 동안 Job 이 끝났다면 Worker 가 아닌 프로세스를 멈춘 것이다.
        self.assertFalse(fault_applied(fault, ended_at(10.0)))
        self.assertFalse(fault_applied(fault, []))


# 1초마다 50번 남짓 파일에 한 글자씩 덧붙이는 Worker 대역. 준비 파일에 자기 pid 를 남기는 것은 실제 Worker 와 같다.
TICKING_CHILD = '''
import os, sys, time
from pathlib import Path
run_dir = Path(sys.argv[1])
with open(run_dir / 'ticks', 'a') as ticks:
    (run_dir / 'ready-w0').write_text(str(os.getpid()), encoding='utf-8')
    while True:
        ticks.write('.')
        ticks.flush()
        time.sleep(0.02)
'''


class FaultProcessTests(unittest.TestCase):
    """장애는 Popen 이 아니라 Worker 인터프리터에 걸려야 한다. Windows venv 의 python.exe 는 인터프리터를
    자식으로 띄우는 런처라서, 런처를 멈추면 Worker 는 그대로 돈다(첫 W3-pause 측정이 이렇게 무효가 됐다)."""

    def _wait_until(self, condition, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.02)
        self.fail('시간 초과')

    def test_pause_and_kill_reach_the_worker_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory)
            ticks = run_dir / 'ticks'
            process = subprocess.Popen([sys.executable, '-c', TICKING_CHILD, directory])
            try:
                self._wait_until(lambda: (run_dir / 'ready-w0').exists() and ticks.exists())
                self._wait_until(lambda: (run_dir / 'ready-w0').read_text(encoding='utf-8'))
                pid = worker_pid(run_dir, 0)

                suspend(pid)
                try:
                    time.sleep(0.2)
                    paused = ticks.stat().st_size
                    time.sleep(0.5)
                    self.assertEqual(ticks.stat().st_size, paused)
                finally:
                    resume(pid)
                self._wait_until(lambda: ticks.stat().st_size > paused)

                terminate(pid)
                process.wait(timeout=10)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


class WorkerMetricsTests(unittest.TestCase):
    def test_counts_jobs_per_worker_and_usage(self):
        events = [
            {'type': 'job', 'worker': 0, 'start': 0.0, 'end': 2.0},
            {'type': 'job', 'worker': 0, 'start': 2.0, 'end': 3.0},
            {'type': 'stage', 'worker': 1, 'start': 0.0, 'end': 1.0},
            {'type': 'job', 'worker': 1, 'start': 0.0, 'end': 1.5},
        ]
        usages = [
            {'worker': 0, 'cpu_seconds': 1.0, 'peak_memory_bytes': 100},
            {'worker': 1, 'cpu_seconds': 0.5, 'peak_memory_bytes': 300},
        ]

        result = worker_metrics(events, usages, 3)

        self.assertEqual(result['jobs_per_worker'], [2, 1, 0])
        self.assertEqual(result['busy_seconds'], [3.0, 1.5, 0.0])
        self.assertEqual(result['cpu_seconds'], [1.0, 0.5, None])
        self.assertEqual(result['cpu_seconds_total'], 1.5)
        self.assertEqual(result['peak_memory_bytes_max'], 300)

    def test_lock_wait_summary(self):
        result = lock_wait_summary([(0, 1), (2, 3), (1, 2), (0, 1)])

        self.assertEqual(result['samples'], 4)
        self.assertEqual(result['samples_with_wait'], 2)
        self.assertEqual(result['max'], 2)
        self.assertEqual(result['mean'], 0.75)
        self.assertEqual(result['active_max'], 3)

    def test_lock_wait_summary_empty(self):
        self.assertEqual(lock_wait_summary([])['max'], 0)


class SummaryTests(unittest.TestCase):
    def test_median_skips_missing(self):
        runs = [
            {'jobs': {'makespan_seconds': 10.0}},
            {'jobs': {'makespan_seconds': 30.0}},
            {'jobs': {'makespan_seconds': 20.0}},
            {'jobs': {}},
        ]

        result = median_summary(runs, ['jobs.makespan_seconds', 'jobs.missing'])

        self.assertEqual(result, {'jobs.makespan_seconds': 20.0, 'jobs.missing': None})

    def test_scaling(self):
        self.assertEqual(scaling(100.0, 25.0, 4), (4.0, 1.0))
        self.assertEqual(scaling(100.0, 50.0, 4), (2.0, 0.5))
        self.assertEqual(scaling(None, 50.0, 4), (None, None))

    def test_markdown_table_uses_single_worker_as_base(self):
        def result(workers, makespan):
            return {
                'scenario': 'W1',
                'workers': workers,
                'repeat': 3,
                'valid_runs': 3,
                'summary': {
                    'jobs.makespan_seconds': makespan,
                    'jobs.throughput_per_minute': 64 / makespan * 60,
                    'jobs.wait.mean': 1.0,
                    'jobs.wait.p95': 2.0,
                    'jobs.run.mean': 2.0,
                    'jobs.run.p95': 2.4,
                    'jobs.failure_rate': 0.0,
                    'jobs.same_company_overlap.pairs': 0,
                },
            }

        table = markdown_table([result(2, 64.0), result(1, 128.0)])
        lines = table.splitlines()

        self.assertEqual(len(lines), 4)
        self.assertIn('| W1 | 1 |', lines[2])
        self.assertIn('| 2.00 | 100.0% |', lines[3])

    def test_markdown_table_has_a_table_per_scenario_group(self):
        def result(scenario, summary):
            return {
                'scenario': scenario, 'workers': 2, 'repeat': 1, 'valid_runs': 1, 'summary': summary,
            }

        table = markdown_table([
            result('W3-kill', {'faults.reaped': 1, 'faults.fenced': 0, 'faults.stuck_seconds': 14.0}),
            result('W2', {'requests.total': 800, 'jobs.total': 640, 'jobs.queued_duplicates.max_queued': 48}),
        ])
        consistency, fault = table.split('\n\n')

        self.assertIn('| W2 | 2 | 1/1 | 800 | 640 | 48 |', consistency)
        self.assertIn('| W3-kill | 2 | 1/1 | 1 | - | - | 0 | 14.00 |', fault)


class FakePipelineRandomnessTests(unittest.TestCase):
    def test_delay_is_deterministic_and_within_jitter(self):
        first = stage_delay(42, 'BENCH0001', 'classify', 1.0, jitter=0.2)
        second = stage_delay(42, 'BENCH0001', 'classify', 1.0, jitter=0.2)

        self.assertEqual(first, second)
        self.assertGreaterEqual(first, 0.8)
        self.assertLessEqual(first, 1.2)

    def test_delay_depends_on_company_and_weight(self):
        base = stage_delay(42, 'BENCH0001', 'draft', 1.0)

        self.assertNotEqual(base, stage_delay(42, 'BENCH0002', 'draft', 1.0))
        self.assertAlmostEqual(stage_delay(42, 'BENCH0001', 'draft', 1.0, weight=8.0), base * 8)

    def test_error_rate_bounds(self):
        self.assertFalse(stage_fails(42, 'BENCH0001', 'classify', 0.0))
        self.assertTrue(stage_fails(42, 'BENCH0001', 'classify', 1.0))

    def test_error_rate_is_roughly_respected(self):
        failures = sum(stage_fails(7, f'BENCH{index:04d}', 'draft', 0.1) for index in range(2000))

        self.assertGreater(failures, 140)
        self.assertLess(failures, 260)


class SeedPlanTests(unittest.TestCase):
    def test_w1_weights(self):
        self.assertEqual(company_weights('W1', 3), [1.0, 1.0, 1.0])

    def test_skew_puts_long_job_first(self):
        weights = company_weights('W1-skew', 4)

        self.assertEqual(weights[0], SKEW_FACTOR)
        self.assertEqual(weights[1:], [1.0, 1.0, 1.0])

    def test_unknown_scenario(self):
        with self.assertRaises(ValueError):
            company_weights('W9', 3)

    def test_fault_target_runs_first(self):
        self.assertEqual(company_weights('W3-kill', 3), [FAULT_TARGET_FACTOR, 1.0, 1.0])
        self.assertEqual(company_weights('W3-long', 2, target_factor=15.0), [15.0, 1.0])

    # Job 하나의 기준 지연이 2초이고 STALE 이 10초면 긴 Job 은 30초가 되어야 한다.
    def test_long_job_runs_three_times_stale(self):
        self.assertEqual(fault_target_factor('long', 10.0, 2.0), 15.0)
        self.assertEqual(fault_target_factor('kill', 10.0, 2.0), FAULT_TARGET_FACTOR)


class BenchDatabaseGuardTests(unittest.TestCase):
    def test_only_bench_databases_are_allowed(self):
        self.assertEqual(check_bench_name('sai_bench'), 'sai_bench')
        for name in ('sai', 'sai_bench_copy', 'bench', '', None):
            with self.subTest(name=name), self.assertRaises(BenchDatabaseError):
                check_bench_name(name)


# 가짜 AI 단계가 실제 Worker 경로(claim_job → run_job → run_ingestion → process_documents)에
# 제대로 끼워지는지 확인한다. 여기서 깨지면 하니스가 엉뚱한 것을 재고 있다는 뜻이다.
class HarnessWiringTests(TestCase):
    def config(self, companies, error_rate=0.0):
        return {
            'stage_seconds': {stage: 0.0 for stage in DEFAULT_STAGE_SECONDS},
            'jitter': 0.0,
            'error_rate': error_rate,
            'seed': 1,
            'companies': companies,
        }

    def drain(self, companies, error_rate=0.0):
        from sources import worker

        log = MemoryLog()
        pipeline = FakePipeline(self.config(companies, error_rate), 0, log)
        with patched_worker(pipeline, log, 0):
            processed = worker.drain()

        return processed, log.events

    def test_real_worker_runs_every_fake_stage(self):
        from sources.classifier import CLASSIFIER_VERSION
        from sources.models import IngestionJob, RawDocument

        companies = seed(company_weights('W1', 3), documents_per_company=2)

        processed, events = self.drain(companies)

        self.assertEqual(processed, 3)
        statuses = set(IngestionJob.objects.values_list('status', flat=True))
        self.assertEqual(statuses, {IngestionJob.Status.SUCCEEDED})
        self.assertFalse(IngestionJob.objects.filter(started_at__isnull=True).exists())

        stages = [event['stage'] for event in events if event['type'] == 'stage']
        self.assertEqual(sorted(stages), sorted(STAGES * 3))
        job_events = [event for event in events if event['type'] == 'job']
        self.assertEqual(len(job_events), 3)
        self.assertEqual({event['status'] for event in job_events}, {'SUCCEEDED'})

        self.assertFalse(RawDocument.objects.exclude(classifier_version=CLASSIFIER_VERSION).exists())

    # 한 번 처리한 회사에 Job 이 또 오면 실제 코드처럼 할 일이 없다고 보고 AI 단계를 건너뛰어야 한다.
    def test_second_job_of_a_processed_company_skips_the_ai_stages(self):
        from companies.models import Company
        from sources.ingestion import has_pending_work
        from sources.models import IngestionJob

        companies = seed(company_weights('W1', 1), documents_per_company=2)
        self.drain(companies)
        company = Company.objects.get()
        self.assertFalse(has_pending_work(company))

        first = IngestionJob.objects.get()
        IngestionJob.objects.create(
            company=company, connection=first.connection, kind=IngestionJob.Kind.PROCESS,
            item_ids=first.item_ids,
        )
        processed, events = self.drain(companies)

        self.assertEqual(processed, 1)
        self.assertEqual([event['type'] for event in events], ['job_start', 'job'])

    def test_injected_errors_make_jobs_partial(self):
        from sources.models import IngestionJob

        companies = seed(company_weights('W1', 2), documents_per_company=1)

        self.drain(companies, error_rate=1.0)

        jobs = list(IngestionJob.objects.all())
        self.assertEqual({job.status for job in jobs}, {IngestionJob.Status.PARTIAL})
        codes = {error['code'] for job in jobs for error in job.errors}
        self.assertEqual(codes, {INJECTED_ERROR})

    # Worker 프로세스는 배포의 다중 Worker 구성과 같은 run_jobs --no-schedule 을 돈다. 주기 작업은 돌지 않는다.
    def test_worker_runs_jobs_without_the_schedule(self):
        from sources.models import IngestionJob

        companies = seed(company_weights('W1', 2), documents_per_company=1)
        log = MemoryLog()
        pipeline = FakePipeline(self.config(companies), 0, log)
        command = worker_command({'idle_seconds': 0, 'stop_after_idle': 1}, 0)

        with (
            patched_worker(pipeline, log, 0),
            patch('sources.worker._run_schedule') as schedule,
        ):
            call_command(*command, stdout=StringIO())

        schedule.assert_not_called()
        self.assertEqual(command[:2], ['run_jobs', '--no-schedule'])
        self.assertEqual(
            set(IngestionJob.objects.values_list('status', flat=True)),
            {IngestionJob.Status.SUCCEEDED},
        )
        self.assertEqual(
            [event['worker'] for event in log.events if event['type'] == 'job'], [0, 0]
        )

    # W3 Worker 는 줄인 lease 로 돌고, 연장과 소유권을 잃어 멈춘 일(fencing)을 기록한다.
    def test_w3_worker_shortens_the_lease_and_records_renewals_and_fencing(self):
        from django.conf import settings
        from django.db.models.functions import Now

        from sources import lease, worker
        from sources.models import IngestionJob

        companies = seed(company_weights('W1', 1), documents_per_company=1)
        log = MemoryLog()
        pipeline = FakePipeline(self.config(companies), 0, log)

        with patched_worker(pipeline, log, 0, lease=(1.0, 0.5)):
            self.assertEqual(
                (settings.JOB_LEASE_SECONDS, settings.JOB_HEARTBEAT_SECONDS), (1.0, 0.5)
            )
            claimed = worker.claim_job()
            self.assertTrue(lease.renew(claimed))
            IngestionJob.objects.filter(id=claimed.id).update(
                lease_expires_at=Now() - timedelta(seconds=1)
            )
            self.assertEqual(worker.reap_stale_jobs(), 1)
            worker.run_job(claimed)

        self.assertEqual(
            [(event['type'], event.get('renewed')) for event in log.events],
            [('heartbeat', True), ('job_start', None), ('fenced', None), ('job', None)],
        )
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, IngestionJob.Status.FAILED)

    # W2 요청은 실제 수집 API 뷰와 GitHub 웹훅 처리 함수를 탄다. 만들어진 COLLECT Job 은 Slack·GitHub 를
    # 부르지 않고 가짜 수집 단계를 거쳐 실제 처리 경로로 이어져야 한다.
    @override_settings(INGESTION_RUN_INLINE=False)
    def test_w2_requests_create_collect_jobs_that_run_without_external_calls(self):
        from accounts.models import User
        from sources.models import IngestionJob, RawDocument

        companies = seed_two_sources(1, documents_per_item=1)
        company_id, company = next(iter(companies.items()))

        status, job_id = _post_collect(User.objects.get(id=company['owner']), int(company_id), 'SLACK')
        pushed = _github_push(company)

        self.assertEqual(status, 202)
        self.assertEqual(
            IngestionJob.objects.get(id=job_id).item_ids, [company['items']['SLACK']]
        )
        self.assertEqual(pushed.item_ids, [company['items']['GITHUB']])

        processed, events = self.drain(companies)

        self.assertEqual(processed, 2)
        self.assertEqual(
            set(IngestionJob.objects.values_list('kind', 'status')),
            {(IngestionJob.Kind.COLLECT, IngestionJob.Status.SUCCEEDED)},
        )
        collects = [event for event in events if event.get('stage') == COLLECT_STAGE]
        self.assertEqual(len(collects), 2)
        classified = [
            document for event in events if event.get('stage') == 'classify'
            for document in event['documents']
        ]
        self.assertEqual(sorted(classified), sorted(RawDocument.objects.values_list('id', flat=True)))

    # W3 는 별도 스케줄러 프로세스에서 reaper 만 켠다. reaper 가 정리한 Job 은 나중에 상태가 덮어써져도
    # 기록으로 남아야 한다.
    def test_reaper_only_schedule_records_reaped_jobs(self):
        from sources import worker
        from sources.models import IngestionJob

        seed(company_weights('W1', 1), documents_per_company=1)
        job = IngestionJob.objects.get()
        job.status = IngestionJob.Status.RUNNING
        job.started_at = timezone.now() - timedelta(seconds=20)
        job.save(update_fields=['status', 'started_at'])

        log = MemoryLog()
        with patched_scheduler(log, (10.0, 1.0)):
            self.assertEqual(worker.SCHEDULE_EVERY, timedelta(seconds=1))
            self.assertEqual(worker.run_schedule(timezone.now()), [])

        job.refresh_from_db()
        self.assertEqual(job.status, IngestionJob.Status.FAILED)
        self.assertEqual(
            [(event['type'], event['job'], event['worker']) for event in log.events],
            [('reap', job.id, SCHEDULER)],
        )
