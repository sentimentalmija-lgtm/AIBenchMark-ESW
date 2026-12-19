import copy
import csv
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from test_aggregation import fixture_report
from test_collection_exports import collection

from aibenchmark_esw import cli
from aibenchmark_esw.metrics.comparison import compare_runs, render_comparison


class TestComparison(unittest.TestCase):
    def test_incomplete_memory_dimension_is_unavailable_despite_raw_measurement(self):
        for compiled in (True, False):
            for sampled in (False, True):
                with self.subTest(compiled=compiled, sampled=sampled):
                    report = fixture_report(100, 'incomplete')
                    task = report['tasks'][0]
                    task['compiled'] = compiled
                    task['test_result'].update(completed=False, all_passed=False)
                    task['scores'] = dict.fromkeys(('functional', 'memory', 'safety', 'total'), 0)
                    report['overall_score'] = report['pass_at_1_pct'] = 0
                    if sampled:
                        report = collection([report, fixture_report(100, 'completed')])
                    comparison = compare_runs([report, fixture_report(100, 'other', 'other')])
                    row = next(row for row in comparison['task_rows'] if row['model'] == 'provider/alias')
                    self.assertIsNone(row['memory'])
                    self.assertFalse(row['measured'])
                    model = next(model for model in comparison['models'] if model['model'] == 'provider/alias')
                    self.assertIsNone(model['memory'])
                    healthy = next(row for row in comparison['task_rows'] if row['model'] == 'other')
                    self.assertEqual(healthy['memory'], 100)
                    self.assertTrue(healthy['measured'])
                    self.assertTrue(task['size_metrics']['measured'])
                    self.assertIn('Memory unavailable', render_comparison(comparison))
                    rows = list(csv.DictReader(io.StringIO(render_comparison(comparison, 'csv-long'))))
                    task_row = next(row for row in rows if row['model'] == 'provider/alias' and row.get('task_id') == 'one')
                    self.assertEqual(task_row['memory'], '')

    def report(self, name):
        data = json.loads(Path("results/baseline.json").read_text(encoding="utf-8"))
        data["model_name"] = name
        for task in data["tasks"]:
            task["model_name"] = name
            task["safety_metrics"]["cppcheck_status"] = "disabled"
        data["metadata"] = {
            "dataset_sha256": "same-dataset", "compiler": {"name": "tcc", "version": "0.9.27"},
            "evaluator_sha256": "same-evaluator",
            "static_analysis": {"engine": "builtin", "cppcheck_version": None},
            "platform": {"system": "Windows", "machine": "AMD64"},
            "generation_settings": {"temperature": None, "max_tokens": 4096, "request_timeout_seconds": 60},
        }
        for field in ("tier_weighted_score", "tier_weight_policy", "by_tier", "by_category"):
            data.pop(field, None)  # Editable legacy fixture, without optional derived groups.
        return data

    def test_comparison_keeps_failed_tasks_in_denominator_and_recomputes_summaries(self):
        first, second = self.report("openai/mock"), self.report("anthropic/mock")
        second["tasks"][0]["compiled"] = False
        second["tasks"][0]["test_result"].update(all_passed=False, completed=False)
        second["tasks"][0]["scores"] = dict.fromkeys(("functional", "memory", "safety", "total"), 0)
        second["overall_score"] = 100  # Ignore stale or misleading stored summaries.
        comparison = compare_runs([first, second])
        self.assertEqual(comparison["models"][0]["model"], "openai/mock")
        count = len(first["tasks"])
        expected = round((count - 1) / count * 100, 2)
        self.assertEqual(comparison["models"][1]["score"], expected)
        self.assertEqual(comparison["models"][1]["pass_at_1_pct"], expected)
        self.assertEqual(len(comparison["task_ids"]), count)

    def test_incompatible_inputs_are_rejected(self):
        mutations = [
            lambda data: data["tasks"].pop(),
            lambda data: data["tasks"].append(copy.deepcopy(data["tasks"][0])),
            lambda data: data["metadata"].update(dataset_sha256="other-dataset"),
            lambda data: data["metadata"].update(evaluator_sha256="other-evaluator"),
            lambda data: data["metadata"]["compiler"].update(version="other-version"),
            lambda data: data["metadata"]["platform"].update(machine="other-architecture"),
            lambda data: data["metadata"]["generation_settings"].update(max_tokens=1),
            lambda data: data["metadata"]["generation_settings"].update(request_timeout_seconds=1),
            lambda data: data["tasks"][0].update(weights={"functional": 0.8, "memory": 0.1, "safety": 0.1}),
            lambda data: data["tasks"][0].update(effective_standard="c11"),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                first, second = self.report("one"), self.report("two")
                mutate(second)
                with self.assertRaises(ValueError):
                    compare_runs([first, second])
        with self.assertRaises(ValueError):
            compare_runs([self.report("same"), self.report("same")])

    def test_task_fingerprint_mismatch_is_rejected_even_without_run_provenance(self):
        first, second = self.report("one"), self.report("two")
        first["tasks"][0]["provenance"] = {"task_sha256": "one"}
        second["tasks"][0]["provenance"] = {"task_sha256": "two"}
        first.pop("metadata")
        second.pop("metadata")
        with self.assertRaisesRegex(ValueError, "fingerprints"):
            compare_runs([first, second])

    def test_legacy_missing_provenance_and_partial_usage_are_visible(self):
        first, second = self.report("one"), self.report("two")
        first.pop("metadata")
        first.pop("generation_summary", None)  # Legacy reports did not save this derived summary.
        first["tasks"][0]["generation"] = {"usage": {"total_tokens": 50}, "latency_seconds": 1.25}
        comparison = compare_runs([first, second])
        markdown = render_comparison(comparison)
        self.assertIn("compatibility cannot be fully checked", markdown)
        self.assertIn(f"50 (1/{len(first['tasks'])} task attempts)", markdown)
        self.assertIn(f"1.25 (1/{len(first['tasks'])} task attempts)", markdown)
        self.assertIn("Unknown", markdown)

    def test_report_csv_shares_task_header_and_escapes_unmeasured_rows(self):
        first = fixture_report(0, 'sample-1', '=model')
        task = first['tasks'][0]
        task['size_metrics']['measured'] = False
        task['safety_metrics']['cppcheck_status'] = 'failed'
        task['scores']['memory'] = 0
        second = fixture_report(100, 'sample-2', '=model')
        expected_header = next(csv.reader(io.StringIO(
            render_comparison(compare_runs([fixture_report(model='a'), fixture_report(model='b')]), 'csv-long'))))
        parser = cli.build_parser()
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'report.json'
            output = Path(directory) / 'tasks.csv'
            args = parser.parse_args(['report', '--results', str(source), '--format', 'csv',
                                      '--output', str(output), '--quiet'])
            source.write_text(json.dumps(first), encoding='utf-8')
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(cli.cmd_report(args), 0)
            self.assertEqual(stdout.getvalue(), f'Saved: {output}\n')
            rows = csv.DictReader(io.StringIO(output.read_text(encoding='utf-8')))
            self.assertEqual(rows.fieldnames, expected_header)
            row, = rows
            self.assertEqual((row['model'], row['scope'], row['task_id']), ("'=model", 'task', 'one'))
            self.assertEqual((row['memory'], row['safety'], row['measured']), ('', '', 'False'))

            source.write_text(json.dumps(collection([second, fixture_report(0, 'sample-3', '=model')])),
                              encoding='utf-8')
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.cmd_report(args), 0)
            rows = list(csv.DictReader(io.StringIO(output.read_text(encoding='utf-8'))))
            self.assertEqual([float(row['total']) for row in rows], [100, 0])
            self.assertEqual([row['pass_at_1'] for row in rows], ['True', 'False'])

    def test_csv_round_trip_and_cli_output(self):
        first, second = self.report("one"), self.report("two")
        comparison = compare_runs([first, second])
        rows = list(csv.DictReader(io.StringIO(render_comparison(comparison, "csv"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["score"], "100.0")
        for row, model in zip(rows, comparison['models']):
            for field in ('pass_at_k', 'by_tier', 'by_category'):
                with self.subTest(model=row['model'], field=field):
                    self.assertEqual(json.loads(row[field]), model[field])
        self.assertIn("Pass@1", render_comparison(comparison, "cli"))
        with TemporaryDirectory() as directory:
            files = [Path(directory) / f"{index}.json" for index in range(2)]
            for path, report in zip(files, (first, second)):
                path.write_text(json.dumps(report), encoding="utf-8")
            output = Path(directory) / "comparison.csv"
            args = cli.build_parser().parse_args(["compare", "--results", *map(str, files),
                                                 "--format", "csv", "--output", str(output)])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.cmd_compare(args), 0)
            self.assertEqual(len(list(csv.DictReader(io.StringIO(output.read_text(encoding="utf-8"))))), 2)
            files[1].write_text("{}", encoding="utf-8")
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.cmd_compare(args), 1)
            self.assertIn("Cannot compare reports", errors.getvalue())

    def test_static_analysis_configuration_must_match_and_fallback_is_visible(self):
        first, second = self.report("one"), self.report("two")
        second["metadata"]["static_analysis"] = {"engine": "builtin+cppcheck", "cppcheck_version": "2.fixture"}
        with self.assertRaisesRegex(ValueError, "static_analysis"):
            compare_runs([first, second])
        first["metadata"]["static_analysis"] = dict(second["metadata"]["static_analysis"])
        second["metadata"]["static_analysis"]["cppcheck_version"] = "other-version"
        with self.assertRaisesRegex(ValueError, "static_analysis"):
            compare_runs([first, second])
        second["metadata"]["static_analysis"] = dict(first["metadata"]["static_analysis"])
        for report in (first, second):
            for task in report["tasks"]:
                task["safety_metrics"]["cppcheck_status"] = "completed"
        second["tasks"][0]["safety_metrics"].update(cppcheck_status="failed", cppcheck_diagnostic="tool timed out")
        comparison = compare_runs([first, second])
        self.assertIn("cppcheck failed", render_comparison(comparison))
        row = next(row for row in comparison["models"] if row["model"] == "two")
        self.assertEqual(row["cppcheck_failed_tasks"], 1)
        second["metadata"].pop("static_analysis")
        self.assertIn("static-analysis configuration/version is unknown", render_comparison(compare_runs([first, second])))

    def test_baseline_or_missing_generation_settings_have_named_warning(self):
        first, second = self.report("baseline"), self.report("generated")
        first["metadata"]["generation_settings"] = None
        comparison = compare_runs([first, second])
        for format_name in ("cli", "markdown"):
            rendered = render_comparison(comparison, format_name)
            self.assertIn("baseline: generation settings", rendered)
            self.assertIn("local/baseline", rendered)
        second["metadata"].pop("generation_settings")
        self.assertTrue(any("generated: generation settings" in warning
                            for warning in compare_runs([first, second])["warnings"]))

    def test_os_release_and_execution_settings_are_compared_when_recorded(self):
        first, second = self.report("one"), self.report("two")
        first["metadata"]["platform"]["release"] = "old"
        second["metadata"]["platform"]["release"] = "new"
        with self.assertRaisesRegex(ValueError, "release"):
            compare_runs([first, second])
        second["metadata"]["platform"].pop("release")
        self.assertTrue(any("release is unknown" in warning for warning in compare_runs([first, second])["warnings"]))
        first["metadata"]["execution_settings"] = {"isolation": "process"}
        second["metadata"]["execution_settings"] = {"isolation": "native"}
        with self.assertRaisesRegex(ValueError, "execution_settings"):
            compare_runs([first, second])

    def test_generation_strategy_defaults_and_system_prompt_identity(self):
        first, second = self.report("one"), self.report("two")
        second["metadata"]["generation_settings"].update(prompt_strategy="single", review_turn=False)
        compare_runs([first, second])
        second["metadata"]["generation_settings"]["prompt_strategy"] = "plan"
        with self.assertRaisesRegex(ValueError, "prompt strategy"):
            compare_runs([first, second])
        second["metadata"]["generation_settings"]["prompt_strategy"] = "single"
        second["metadata"]["generation_settings"]["system_prompt_sha256"] = "custom"
        with self.assertRaisesRegex(ValueError, "prompt strategy"):
            compare_runs([first, second])

    def test_known_unreadable_input_provenance_is_rejected(self):
        first, second = self.report("one"), self.report("two")
        first["metadata"]["unreadable_assets"] = {"one": [{"asset": "task/prompt.md", "error": "PermissionError"}]}
        with self.assertRaisesRegex(ValueError, "unreadable"):
            compare_runs([first, second])
