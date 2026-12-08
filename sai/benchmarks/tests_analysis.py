import inspect
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from django.db import connection
from django.test import TransactionTestCase

from sources import worker
from sources.models import IngestionJob

from .worker_scaling.explain import (
    CLAIM_INDEX,
    QUERIES,
    RUNNING_INDEX,
    QUEUED_INDEX,
    explain,
    measure_history,
    summarize_plan,
)
from .worker_scaling.metrics import (
    CLAIM_RETRY_MESSAGE,
    claim_retries,
    container_summary,
    parse_container_stats,
    parse_size,
)
from .worker_scaling.results_doc import (
    ManifestError,
    Report,
    load_manifest,
    lower_bound,
    render,
    stat,
)
from .worker_scaling.runner import ContainerMonitor


class ClaimRetryTests(unittest.TestCase):
    def test_counts_retries_per_worker(self):
        logs = [
            f'INFO sources.worker {CLAIM_RETRY_MESSAGE} job=1\nINFO 다른 로그\n'
            f'INFO sources.worker {CLAIM_RETRY_MESSAGE} job=2\n',
            '',
            f'INFO sources.worker [worker 2] {CLAIM_RETRY_MESSAGE} job=3\n',
        ]

        self.assertEqual(claim_retries(logs), {'per_worker': [2, 0, 1], 'total': 3})

    # 로그 문구가 바뀌면 재시도가 조용히 0 으로 집계된다. claim_job 이 실제로 남기는 문구와 같아야 한다.
    def test_message_matches_what_claim_job_logs(self):
        self.assertIn(CLAIM_RETRY_MESSAGE, inspect.getsource(worker.claim_job))


class ContainerStatsTests(unittest.TestCase):
    LINE = json.dumps({
        'BlockIO': '0B / 0B', 'CPUPerc': '112.50%', 'Container': 'abc', 'ID': 'abc',
        'MemPerc': '0.22%', 'MemUsage': '101.5MiB / 45.87GiB', 'Name': 'sai-bench-db',
        'NetIO': '1kB / 2kB', 'PIDs': '9',
    })

    def test_parses_cpu_and_memory(self):
        self.assertEqual(
            parse_container_stats(self.LINE),
            {'cpu_percent': 112.5, 'memory_bytes': 101.5 * 1024 ** 2},
        )

    def test_size_units(self):
        self.assertEqual(parse_size('0B'), 0)
        self.assertEqual(parse_size('1.5kB'), 1500)
        self.assertEqual(parse_size('2GiB'), 2 * 1024 ** 3)
        with self.assertRaises(ValueError):
            parse_size('3XB')

    def test_summary(self):
        summary = container_summary([
            {'cpu_percent': 10.0, 'memory_bytes': 100},
            {'cpu_percent': 30.0, 'memory_bytes': 300},
            {'cpu_percent': 20.0, 'memory_bytes': 200},
        ])

        self.assertEqual(summary['samples'], 3)
        self.assertEqual(summary['cpu_percent_mean'], 20.0)
        self.assertEqual(summary['cpu_percent_max'], 30.0)
        self.assertEqual(summary['memory_bytes_max'], 300)
        self.assertIsNone(container_summary([])['cpu_percent_mean'])

    def test_monitor_samples_until_stopped(self):
        calls = []

        def sample(name):
            calls.append(name)
            return {'cpu_percent': 1.0, 'memory_bytes': 10}

        monitor = ContainerMonitor('db', interval=0.01, sample=sample).start()
        deadline = time.monotonic() + 5
        while len(calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        monitor.stop()

        summary = monitor.summary()
        self.assertEqual(summary['name'], 'db')
        self.assertGreaterEqual(summary['samples'], 3)
        self.assertIsNone(summary['error'])
        self.assertEqual(set(calls), {'db'})

    # docker 가 없거나 컨테이너 이름이 틀려도 측정은 계속한다. 샘플링만 멈추고 이유를 남긴다.
    def test_monitor_records_the_error_and_stops_sampling(self):
        def sample(name):
            raise subprocess.CalledProcessError(1, ['docker', 'stats'])

        monitor = ContainerMonitor('missing', interval=0.01, sample=sample).start()
        monitor.stop()

        self.assertIn('CalledProcessError', monitor.summary()['error'])
        self.assertEqual(monitor.summary()['samples'], 0)


class SummarizePlanTests(unittest.TestCase):
    def test_walks_nodes_and_totals_filtered_rows_over_loops(self):
        plan = {
            'Plan': {
                'Node Type': 'Limit', 'Shared Hit Blocks': 7, 'Shared Read Blocks': 3,
                'Plans': [{
                    'Node Type': 'Nested Loop',
                    'Plans': [
                        {
                            'Node Type': 'Index Scan', 'Index Name': 'pkey', 'Relation Name': 'job',
                            'Rows Removed by Filter': 100, 'Actual Loops': 1,
                        },
                        {
                            'Node Type': 'Seq Scan', 'Relation Name': 'job',
                            'Rows Removed by Filter': 5, 'Actual Loops': 4,
                        },
                    ],
                }],
            },
            'Planning Time': 0.1,
            'Execution Time': 2.5,
        }

        summary = summarize_plan(plan)

        self.assertEqual(summary['nodes'], 'Limit → Nested Loop → Index Scan(pkey) → Seq Scan(job)')
        self.assertEqual(summary['indexes'], ['pkey'])
        self.assertEqual(summary['seq_scans'], 1)
        self.assertEqual(summary['rows_removed_by_filter'], 120)
        self.assertEqual(summary['shared_hit_blocks'] + summary['shared_read_blocks'], 10)
        self.assertEqual(summary['execution_ms'], 2.5)


# EXPLAIN ANALYZE 는 문장을 실제로 실행한다. 잡은 SQL 과 측정이 모두 롤백되는지, 실제 PostgreSQL 에서 확인한다.
class ExplainHistoryTests(TransactionTestCase):
    def indexes(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'sources_ingestionjob'"
            )
            return {row[0] for row in cursor.fetchall()}

    def test_captures_real_statements_and_rolls_everything_back(self):
        options = SimpleNamespace(companies=6, queued=4, running=2, expired=1, seed=1, repeat=1)
        before_indexes = self.indexes()

        result = measure_history(30, options)

        statements = result['statements']
        self.assertIn('NOT EXISTS', statements['claim.select'])
        self.assertIn('SKIP LOCKED', statements['claim.select'])
        self.assertNotIn('NOT EXISTS', statements['before.claim'])
        self.assertIn('"lease_expires_at" <', statements['reaper.select'])
        self.assertNotIn('lease_expires_at" <', statements['before.reaper'])
        self.assertIn('lease_token', statements['heartbeat.renew'])
        self.assertEqual(len(result['queries']), len(QUERIES))
        for query in result['queries']:
            self.assertTrue(query['nodes'])
            self.assertIsNotNone(query['execution_ms'])
        # 지운 인덱스(부분 유니크 2개, claim 인덱스)는 롤백으로 돌아온다.
        self.assertEqual(self.indexes(), before_indexes)
        self.assertTrue({QUEUED_INDEX, RUNNING_INDEX, CLAIM_INDEX} <= before_indexes)
        # claim·reaper·heartbeat 를 실행해 SQL 을 잡았지만 상태는 그대로다. idle 측정을 위해 큐만 비웠다.
        self.assertEqual(result['tables']['busy']['rows'], 30 + 4 + 2)
        self.assertEqual(result['tables']['idle']['rows'], 30)
        self.assertFalse(IngestionJob.objects.filter(
            status__in=[IngestionJob.Status.QUEUED, IngestionJob.Status.RUNNING]
        ).exists())
        self.assertFalse(IngestionJob.objects.filter(errors__isnull=False).exists())

    # 새 인덱스 후보는 측정 트랜잭션 안에서만 만들어 본다. 끝나면 남지 않는다.
    def test_trial_index_exists_only_inside_the_measurement(self):
        before_indexes = self.indexes()

        plan = explain(
            "SELECT id FROM sources_ingestionjob WHERE created_at > now() ORDER BY created_at LIMIT 1",
            create_indexes=('CREATE INDEX bench_trial_created ON sources_ingestionjob (created_at)',),
        )

        self.assertIn('Plan', plan)
        self.assertEqual(self.indexes(), before_indexes)
        self.assertNotIn('bench_trial_created', before_indexes)


def run_result(workers, makespan, valid=True, **extra):
    return {
        'valid': valid,
        'origin': '2026-12-08T01:00:00+00:00',
        'jobs': {
            'makespan_seconds': makespan,
            'throughput_per_minute': 64 / makespan * 60,
            'total': 64,
            'wait': {'p95': makespan * 0.9},
            'run': {'count': 64, 'mean': 2.0, 'max': 2.4},
            'same_company_overlap': {'pairs': 0},
        },
        **extra,
    }


def result_file(commit, scenario, workers, makespans, valid=None):
    valid = valid or [True] * len(makespans)
    runs = [run_result(workers, value, flag) for value, flag in zip(makespans, valid)]

    return {
        'scenario': scenario,
        'workers': workers,
        'repeat': len(runs),
        'valid_runs': sum(valid),
        'environment': {'commit': commit, 'dirty': False, 'python': '3.12.1'},
        'runs': runs,
    }


class ResultsDocTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        files = {
            'b-w1.json': result_file('aaaaaaa', 'W1', 1, [128.0, 130.0, 129.0]),
            'b-w4.json': result_file('aaaaaaa', 'W1', 4, [32.0, 33.0, 34.0]),
            'a-w1.json': result_file('bbbbbbb', 'W1', 1, [128.0, 127.0, 126.0]),
            # 무효인 반복(999초)은 계산에서 빠져야 한다.
            'a-w4.json': result_file('bbbbbbb', 'W1', 4, [32.0, 999.0, 33.0], [True, False, True]),
        }
        for name, data in files.items():
            (self.root / name).write_text(json.dumps(data), encoding='utf-8')
        self.manifest = self.root / 'manifest.json'
        self.manifest.write_text(json.dumps({
            'before': 'aaaaaaa', 'after': 'bbbbbbb', 'results': list(files),
        }), encoding='utf-8')

    def tearDown(self):
        self.directory.cleanup()

    def report(self):
        return Report(load_manifest(self.manifest, self.root))

    def test_statistics_use_only_valid_runs(self):
        item = self.report().get('bbbbbbb', 'W1', 4)

        self.assertEqual(stat(item, 'jobs.makespan_seconds'), {'median': 32.5, 'min': 32.0, 'max': 33.0})
        # 하한: max(가장 긴 Job 2.4초, 전체 일 128초 / Worker 4개)
        self.assertEqual(lower_bound(item), 32.0)

    def test_scaling_uses_the_same_commit_as_base(self):
        report = self.report()

        self.assertEqual(report.scaling('aaaaaaa', 'W1', 4), (129.0 / 33.0, 129.0 / 33.0 / 4))
        self.assertEqual(report.scaling('bbbbbbb', 'W1', 4), (127.0 / 32.5, 127.0 / 32.5 / 4))

    def test_write_then_check(self):
        document = 'intro\n<!-- results:w1 -->\n오래된 표\n<!-- /results:w1 -->\n해석은 그대로\n'

        updated, changed, missing = render(document, self.report())

        self.assertEqual(changed, ['w1'])
        self.assertIn('| 4 | 3/3 → 2/3 | 33.00 (32.00~34.00) | 32.50 (32.00~33.00) |', updated)
        self.assertTrue(updated.startswith('intro\n') and updated.endswith('해석은 그대로\n'))
        self.assertIn('w2', missing)
        self.assertEqual(render(updated, self.report())[1], [])

    def test_check_finds_a_hand_edited_number(self):
        updated, _, _ = render('<!-- results:w1 -->\n<!-- /results:w1 -->\n', self.report())
        edited = updated.replace('32.50 (32.00~33.00)', '30.00 (32.00~33.00)')

        self.assertEqual(render(edited, self.report())[1], ['w1'])

    def explain_file(self, queries_by_history):
        data = {
            'environment': {'commit': 'ccccccc'},
            'config': {'repeat': 7},
            'results': [
                {'history': history, 'queries': [
                    {'label': label, 'execution_ms': value} for label, value in queries.items()
                ]}
                for history, queries in queries_by_history.items()
            ],
        }
        (self.root / 'explain.json').write_text(json.dumps(data), encoding='utf-8')
        manifest = json.loads(self.manifest.read_text(encoding='utf-8'))
        self.manifest.write_text(json.dumps({**manifest, 'explain': 'explain.json'}), encoding='utf-8')

    def test_summary_without_w2_w3_or_explain(self):
        summary = self.report().summary()

        # 배율의 기준은 각 커밋의 Worker 1개: 129 / 33, 127 / 32.5
        self.assertIn('| W1 처리량 배율, Worker 4개 (효율) | 3.91배 (97.7%) | 3.91배 (97.7%) |', summary)
        self.assertIn('| W2 같은 회사 Job 동시 실행(쌍) | - | - |', summary)
        self.assertNotIn('ms)', summary)
        # 반복 횟수는 결과 파일의 repeat 에서 읽는다 (무효인 반복도 센다).
        self.assertIn('개선 전 `aaaaaaa`, 개선 후 `bbbbbbb`, Mock 지연, 3회 반복', summary)

    def test_summary_uses_the_largest_history_and_prefers_the_claim_index(self):
        self.explain_file({
            1_000: {'개선 전 claim (회사 배타 없음, 개선 전 스키마)': 0.05},
            100_000: {
                '개선 전 claim (회사 배타 없음, 개선 전 스키마)': 4.8,
                '개선 후 claim (회사 배타 NOT EXISTS)': 4.9,
                '개선 후 claim + claim 인덱스 (S3)': 0.025,
                '빈 큐: 개선 전 claim (개선 전 스키마)': 3.2,
                '빈 큐: 개선 후 claim': 0.016,
            },
        })

        summary = self.report().summary()

        self.assertIn('| 큐가 바쁠 때 claim (이력 100,000건, ms) | 4.800 | 0.025 |', summary)
        # claim 인덱스를 재지 않은 결과에서는 예전 이름을 쓴다. 없는 쿼리는 '-'.
        self.assertIn('| 큐가 빌 때 claim (이력 100,000건, ms) | 3.200 | 0.016 |', summary)
        self.assertIn('| reaper 정리 대상 조회 (이력 100,000건, ms) | - | - |', summary)
        self.assertIn('실행 계획: `ccccccc`', summary)

    def test_unknown_block(self):
        with self.assertRaises(ManifestError):
            render('<!-- results:nope -->\n<!-- /results:nope -->\n', self.report())

    def test_manifest_rejects_other_commits_and_duplicates(self):
        (self.root / 'c-w1.json').write_text(
            json.dumps(result_file('ccccccc', 'W1', 1, [1.0])), encoding='utf-8'
        )
        data = json.loads(self.manifest.read_text(encoding='utf-8'))
        self.manifest.write_text(json.dumps({**data, 'results': data['results'] + ['c-w1.json']}))
        with self.assertRaises(ManifestError):
            load_manifest(self.manifest, self.root)

        self.manifest.write_text(json.dumps({**data, 'results': data['results'] + ['a-w1.json']}))
        with self.assertRaises(ManifestError):
            load_manifest(self.manifest, self.root)
