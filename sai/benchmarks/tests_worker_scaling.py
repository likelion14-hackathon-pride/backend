import unittest

from django.test import TestCase

from .worker_scaling.database import BenchDatabaseError, check_bench_name
from .worker_scaling.fake_pipeline import (
    DEFAULT_STAGE_SECONDS,
    INJECTED_ERROR,
    STAGES,
    FakePipeline,
    MemoryLog,
    patched_worker,
    stage_delay,
    stage_fails,
)
from .worker_scaling.metrics import (
    company_overlap,
    describe,
    job_metrics,
    lock_wait_summary,
    median_summary,
    percentile,
    scaling,
    worker_metrics,
)
from .worker_scaling.report import markdown_table
from .worker_scaling.seed import SKEW_FACTOR, company_weights, seed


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

    def test_injected_errors_make_jobs_partial(self):
        from sources.models import IngestionJob

        companies = seed(company_weights('W1', 2), documents_per_company=1)

        self.drain(companies, error_rate=1.0)

        jobs = list(IngestionJob.objects.all())
        self.assertEqual({job.status for job in jobs}, {IngestionJob.Status.PARTIAL})
        codes = {error['code'] for job in jobs for error in job.errors}
        self.assertEqual(codes, {INJECTED_ERROR})

    def test_scheduler_is_disabled(self):
        from sources import worker

        log = MemoryLog()
        pipeline = FakePipeline(self.config({}), 0, log)
        with patched_worker(pipeline, log, 0):
            self.assertEqual(worker._run_schedule(None), [])
