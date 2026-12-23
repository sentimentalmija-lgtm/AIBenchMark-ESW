import json
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from test_aggregation import fixture_report

from aibenchmark_esw.metrics.reporter import BenchmarkReporter
from aibenchmark_esw.metrics.sarif_sources import generate_sarif
from aibenchmark_esw.provenance import text_sha256
from aibenchmark_esw.sandbox.executor import ExecutionSandbox
from aibenchmark_esw.sandbox.process_runner import OutputLimitExceeded
from aibenchmark_esw.sandbox.static_analyzer import StaticAnalyzer


class TestAnalyzerSourceIdentity(unittest.TestCase):
    def test_contained_compiler_warnings_keep_exact_candidate_identity(self):
        from aibenchmark_esw.dataset import DatasetLoader
        task = DatasetLoader().get_task('tier1_crc16')
        for mode in ('container', 'bwrap'):
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                root = Path(directory)
                source, output = root / 'candidate.c', root / 'candidate.o'
                source.write_text('int candidate;')
                executor = ExecutionSandbox(compiler_path='gcc', warnings=True, hardening='off')
                executor.containment = SimpleNamespace(mode=mode)
                log = (b'/workspace/candidate.c:1:1: warning: candidate [-Wunused-variable]\n'
                       b'/workspace/include/candidate.c:1:1: warning: header [-Wshadow]\n'
                       b'/workspace/aibenchmark_tests_0.c:1:1: warning: harness [-Wshadow]\n')
                def run(command, output=output, log=log, **options):
                    output.write_bytes(b'object')
                    return SimpleNamespace(stdout=log, stderr=b'', returncode=0)
                with patch.object(executor, '_run_contained', side_effect=run):
                    result = executor._compile(task, [source], output, object_only=True)
                self.assertTrue(result.success, result.output)
                self.assertEqual(len(result.findings), 1)
                self.assertEqual(result.findings[0]['source_origin'], 'candidate')
                self.assertEqual(result.findings[0]['file'], '/workspace/candidate.c')

    def test_contained_cppcheck_keeps_candidate_and_header_distinct(self):
        for mode in ('container', 'bwrap'):
            with self.subTest(mode=mode), TemporaryDirectory() as directory:
                source = Path(directory) / 'candidate.c'
                source.write_text('int candidate;')
                output = (b'warning:probe:/workspace/candidate.c:1:source\n'
                          b'warning:probe:/workspace/include/candidate.c:1:header\n'
                          b'warning:probe:candidate.c:1:ambiguous\n')
                executor = SimpleNamespace(containment=SimpleNamespace(mode=mode), cancel_event=None,
                    _run_contained=lambda *args, output=output, **kwargs: SimpleNamespace(stdout=output, stderr=b'', returncode=0))
                metrics = StaticAnalyzer(cppcheck_cmd='fake').analyze(source, executor=executor)
                self.assertEqual(metrics.cppcheck_status, 'completed')
                self.assertEqual([row['source_origin'] for row in metrics.findings],
                                 ['candidate', 'other', 'unknown'])
                result = BenchmarkReporter.from_json_dict(fixture_report())[0]
                result.safety_metrics.findings = metrics.findings
                result.provenance = {'candidate_sha256': text_sha256(source.read_text()),
                                     'candidate_inputs': ['/workspace/candidate.c']}
                entries = json.loads(generate_sarif([result], source_root=source.parent,
                    source_mapping={result.task_id: source.name}))['runs'][0]['results']
                self.assertEqual(['locations' in entry for entry in entries], [True, False, False])

    def test_concurrent_failure_status_stays_with_invocation(self):
        analyzer = StaticAnalyzer(cppcheck_cmd='fake-cppcheck')
        paused, release = threading.Event(), threading.Event()
        original = analyzer._run_cppcheck

        def run(cmd, **kwargs):
            if Path(cmd[-1]).name == 'a.c':
                raise subprocess.TimeoutExpired('A-specific command', 30)
            return SimpleNamespace(stdout=b'', stderr=b'B-specific failure', returncode=7)

        def wrapped(source, *args):
            value = original(source, *args)
            if source.name == 'a.c':
                paused.set()
                self.assertTrue(release.wait(5))
            return value

        with TemporaryDirectory() as directory, patch('aibenchmark_esw.sandbox.static_analyzer.run_bounded', run), patch.object(analyzer, '_run_cppcheck', wrapped):
            a, b = Path(directory) / 'a.c', Path(directory) / 'b.c'
            a.write_text('int a;')
            b.write_text('int b;')
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(analyzer.analyze, a)
                try:
                    self.assertTrue(paused.wait(5))
                    other = pool.submit(analyzer.analyze, b).result(timeout=5)
                finally:
                    release.set()
                first = pending.result(timeout=5)
        self.assertEqual(first.cppcheck_status, 'timeout')
        self.assertIn('A-specific', first.cppcheck_diagnostic)
        self.assertEqual(other.cppcheck_status, 'failed')
        self.assertIn('B-specific', other.cppcheck_diagnostic)

    def test_cppcheck_preserves_header_identity_and_candidate_origin(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'candidate.c'
            source.write_text('int candidate;')
            header = source.parent / 'include' / 'candidate.c'
            output = f'warning:probe:{header}:1:header\nwarning:probe:{source}:1:source\nwarning:probe:candidate.c:1:ambiguous\n'.encode()
            with patch('aibenchmark_esw.sandbox.static_analyzer.run_bounded', return_value=SimpleNamespace(stdout=output, stderr=b'', returncode=0)):
                findings = StaticAnalyzer(cppcheck_cmd='fake').analyze(source).findings
            self.assertEqual(findings[0]['file'], str(header))
            self.assertEqual([item['source_origin'] for item in findings], ['other', 'candidate', 'unknown'])

    def test_output_limit_and_success_remain_independent(self):
        analyzer = StaticAnalyzer(cppcheck_cmd='fake')
        paused, release = threading.Event(), threading.Event()
        original = analyzer._run_cppcheck

        def run(cmd, **kwargs):
            if Path(cmd[-1]).name == 'limited.c':
                raise OutputLimitExceeded(b'overflow', 10)
            return SimpleNamespace(stdout=b'', stderr=b'', returncode=0)

        def wrapped(source, *args):
            value = original(source, *args)
            if source.name == 'limited.c':
                paused.set()
                self.assertTrue(release.wait(5))
            return value

        with TemporaryDirectory() as directory, patch('aibenchmark_esw.sandbox.static_analyzer.run_bounded', run), patch.object(analyzer, '_run_cppcheck', wrapped):
            limited, success = Path(directory) / 'limited.c', Path(directory) / 'success.c'
            limited.write_text('int limited;')
            success.write_text('int success;')
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(analyzer.analyze, limited)
                try:
                    self.assertTrue(paused.wait(5))
                    completed = pool.submit(analyzer.analyze, success).result(timeout=5)
                finally:
                    release.set()
                failed = pending.result(timeout=5)
        self.assertEqual(failed.cppcheck_status, 'failed')
        self.assertIn('Output limit', failed.cppcheck_diagnostic)
        self.assertEqual(completed.cppcheck_status, 'completed')
        self.assertIsNone(completed.cppcheck_diagnostic)

    def test_source_origin_roundtrips_and_invalid_origin_rejected(self):
        report = fixture_report()
        safety = report['tasks'][0]['safety_metrics']
        safety.update(warning_count=1, findings=[dict(rule_id='probe', engine='cppcheck', severity='warning', message='probe', file='temporary.c', source_origin='candidate')])
        report['tasks'][0]['scores'].update(safety=97, total=99.4)
        parsed = BenchmarkReporter.from_json_dict(report)
        self.assertEqual(parsed[0].safety_metrics.findings[0]['source_origin'], 'candidate')
        safety['findings'][0]['source_origin'] = 'unverified'
        with self.assertRaisesRegex(ValueError, 'source_origin'):
            BenchmarkReporter.from_json_dict(report)

    def test_only_verified_candidate_origin_and_valid_lines_publish(self):
        result = BenchmarkReporter.from_json_dict(fixture_report())[0]
        source = 'int candidate(void) { return 0; }\n'
        result.provenance = {'candidate_sha256': text_sha256(source)}
        cases = [
            ('api.h', 40, None, False),
            ('include/candidate.c', 1, None, False),
            ('candidate.c', 1, None, False),
            ('temporary.c', 1, 'candidate', False),
            ('include/candidate.c', 1, 'candidate', False),
            ('candidate.c', 1, 'candidate', True),
            ('candidate.c', 2, 'candidate', False),
            ('api.h', 1, 'other', False),
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'candidate.c').write_text(source)
            cases.append((str(root / 'candidate.c'), 1, None, True))
            for file, line, origin, located in cases:
                with self.subTest(file=file, line=line, origin=origin):
                    finding = dict(rule_id='probe', engine='cppcheck', severity='warning', message='probe', file=file, line=line)
                    if origin:
                        finding['source_origin'] = origin
                    result.safety_metrics.findings = [finding]
                    entry = json.loads(generate_sarif([result], source_root=root, source_mapping={result.task_id: 'candidate.c'}))['runs'][0]['results'][0]
                    self.assertEqual('locations' in entry, located)
                    self.assertEqual(entry['properties']['source_mapping'], 'verified' if located else 'diagnostic-only')
                    if not located:
                        self.assertTrue(entry['properties']['mapping_diagnostic'])

    def test_same_line_header_claim_does_not_merge_with_candidate(self):
        result = BenchmarkReporter.from_json_dict(fixture_report())[0]
        source = 'int candidate;\n'
        result.provenance = {'candidate_sha256': text_sha256(source), 'candidate_source': 'original.c'}
        base = dict(rule_id='probe', engine='builtin', severity='warning', line=1,
                    source_origin='candidate', message='probe')
        result.safety_metrics.findings = [dict(base, file=name) for name in ('candidate.h', 'original.c')]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'candidate.c').write_text(source)
            entries = json.loads(generate_sarif([result], source_root=root,
                source_mapping={result.task_id: 'candidate.c'}))['runs'][0]['results']
        header, candidate = entries
        self.assertNotIn('locations', header)
        self.assertNotIn('partialFingerprints', header)
        self.assertTrue(header['properties']['mapping_diagnostic'])
        self.assertEqual(candidate['properties']['source_mapping'], 'verified')
        self.assertEqual(candidate['locations'][0]['physicalLocation']['region']['startLine'], 1)

    def test_distinct_messages_and_header_paths_are_not_collapsed(self):
        result = BenchmarkReporter.from_json_dict(fixture_report())[0]
        source = 'int candidate;\n'
        result.provenance = {'candidate_sha256': text_sha256(source)}
        base = dict(rule_id='probe', engine='cppcheck', severity='warning', line=1)
        result.safety_metrics.findings = [
            dict(base, file='candidate.c', source_origin='candidate', message='first'),
            dict(base, file='candidate.c', source_origin='candidate', message='second'),
            dict(base, file='include/a.h', source_origin='other', message='header'),
            dict(base, file='other/a.h', source_origin='other', message='header'),
        ]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'candidate.c').write_text(source)
            entries = json.loads(generate_sarif([result], source_root=root, source_mapping={result.task_id: 'candidate.c'}))['runs'][0]['results']
        self.assertEqual(len(entries), 4)
        self.assertNotEqual(entries[0]['partialFingerprints'], entries[1]['partialFingerprints'])
