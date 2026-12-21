import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_aggregation import fixture_report
from test_collection_exports import collection

from aibenchmark_esw import cli
from aibenchmark_esw.dataset import DatasetLoader
from aibenchmark_esw.output_paths import validate_output_paths


class TestOutputPaths(unittest.TestCase):
    def test_offline_exports_protect_collection_sample_checkpoints(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wrapper = root / 'collection.json'
            samples = [fixture_report(100, 'first'), fixture_report(100, 'second')]
            for index, sample in enumerate(samples):
                sample['metadata']['created_at_utc'] = f'2026-10-01T00:00:0{index}Z'
            wrapper.write_text(json.dumps(collection(samples)), encoding='utf-8')
            sidecar = wrapper.with_name(wrapper.name + '.samples')
            sidecar.mkdir()
            checkpoint = sidecar / 'sample-0001.json'
            checkpoint.write_text(json.dumps(samples[0]), encoding='utf-8')
            original = checkpoint.read_bytes()
            other = root / 'other.json'
            other.write_text(json.dumps(fixture_report(100, 'other', 'other-model')), encoding='utf-8')
            standalone = root / 'standalone.json'
            standalone.write_text(json.dumps(samples[0]), encoding='utf-8')
            alias = root / 'linked.md'
            os.link(checkpoint, alias)
            outputs = [checkpoint, alias, sidecar / 'new' / 'report.md']
            symlink = root / 'linked-directory'
            try:
                symlink.symlink_to(sidecar, target_is_directory=True)
            except OSError:
                pass
            else:
                outputs.append(symlink / 'sample-0001.json')
            for command in ('report', 'compare', 'aggregate', 'trend'):
                inputs = [wrapper, other] if command == 'compare' else [wrapper]
                for output in outputs:
                    with self.subTest(command=command, output=output):
                        args = [command, '--results', *map(str, inputs), '--format',
                                'junit' if command == 'report' else 'markdown', '--output', str(output)]
                        with patch('sys.argv', ['aibenchmark-esw', *args]), redirect_stdout(io.StringIO()), \
                                redirect_stderr(io.StringIO()) as errors:
                            with self.assertRaises(SystemExit) as status:
                                cli.main()
                        self.assertEqual(status.exception.code, 1)
                        self.assertIn('would overwrite', errors.getvalue())
                        self.assertEqual(checkpoint.read_bytes(), original)
                        self.assertEqual(alias.read_bytes(), original)
                        self.assertFalse((sidecar / 'new').exists())

            # Comparing standalone runs must also reject a destination within
            # an existing collection's paired checkpoint directory.
            args = cli.build_parser().parse_args(['compare', '--results', str(standalone), str(other),
                                                  '--output', str(checkpoint)])
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.cmd_compare(args), 1)
            self.assertIn('would overwrite', errors.getvalue())
            self.assertEqual(checkpoint.read_bytes(), original)

            export = root / 'report.xml'
            args = cli.build_parser().parse_args(['report', '--results', str(wrapper), '--format', 'junit',
                                                  '--output', str(export)])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.cmd_report(args), 0)
            self.assertTrue(export.is_file())

    def test_eval_cannot_replace_its_source_or_hard_link(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "candidate.c"
            source.write_text(DatasetLoader().get_reference_solution("tier1_crc16"), encoding="utf-8")
            alias = Path(directory) / "alias.json"
            os.link(source, alias)
            original = source.read_bytes()
            for output in (source, source.parent / "." / source.name, alias):
                args = cli.build_parser().parse_args(["eval", "--task", "tier1_crc16",
                    "--solution", str(source), "--output", str(output)])
                with self.subTest(output=output), patch.object(cli, "evaluate_task") as evaluate:
                    with self.assertRaisesRegex(ValueError, "overwrite an input"):
                        cli.cmd_eval(args)
                    evaluate.assert_not_called()
                    self.assertEqual(source.read_bytes(), original)
                    self.assertEqual(alias.read_bytes(), original)

    def test_benchmark_inputs_and_new_files_inside_roots_are_protected(self):
        loader = DatasetLoader()
        for root in cli._input_roots(loader):
            output = root / "must-not-be-created.json"
            with self.subTest(root=root), self.assertRaisesRegex(ValueError, "benchmark inputs"):
                validate_output_paths([output], protected_roots=cli._input_roots(loader))
            self.assertFalse(output.exists())
        with TemporaryDirectory() as directory:
            root = Path(directory) / "tasks"
            root.mkdir()
            source = root / "reference.c"
            source.write_text("original", encoding="utf-8")
            alias = Path(directory) / "alias.c"
            os.link(source, alias)
            with self.assertRaisesRegex(ValueError, "overwrite an input"):
                validate_output_paths([alias], protected_roots=[root])
            self.assertEqual(source.read_text(), "original")

    def test_run_rejects_collisions_and_invalid_save_directory_before_generation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "file"
            existing.write_text("keep", encoding="utf-8")
            cases = [
                ["--save-solutions", directory, "--output", str(root / "tier1_crc16.c")],
                ["--save-solutions", str(existing)],
                ["--save-solutions", str(DatasetLoader().tasks_root)],
            ]
            for flags in cases:
                args = cli.build_parser().parse_args(["run", "--model", "mock",
                    "--tasks", "tier1_crc16", *flags])
                with self.subTest(flags=flags), patch.object(cli.LLMClient, "generate_solution") as generate:
                    with self.assertRaises((ValueError, OSError)), redirect_stdout(io.StringIO()):
                        cli.cmd_run(args)
                    generate.assert_not_called()
            self.assertEqual(existing.read_text(), "keep")
            self.assertFalse((root / "tier1_crc16.c").exists())

    def test_compare_cannot_overwrite_an_input_or_hard_link(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "one.json", root / "two.json"]
            data = json.loads(Path("results/baseline.json").read_text(encoding="utf-8"))
            for index, path in enumerate(paths):
                data["model_name"] = f"model-{index}"
                for task in data["tasks"]:
                    task["model_name"] = data["model_name"]
                path.write_text(json.dumps(data), encoding="utf-8")
            originals = [path.read_bytes() for path in paths]
            alias = root / "alias.md"
            os.link(paths[0], alias)
            for output in (*paths, alias):
                args = cli.build_parser().parse_args(["compare", "--results", *map(str, paths),
                                                     "--output", str(output)])
                with self.subTest(output=output), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(cli.cmd_compare(args), 1)
                self.assertIn("overwrite an input", errors.getvalue())
                self.assertEqual([path.read_bytes() for path in paths], originals)

    def test_existing_output_reports_can_still_be_replaced(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            output.write_text("old output", encoding="utf-8")
            args = cli.build_parser().parse_args(["run", "--tasks", "tier1_crc16", "--output", str(output)])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.cmd_run(args), 0)
            self.assertEqual(json.loads(output.read_text())["overall_score"], 100)

    def test_symlinked_task_folders_and_dangling_input_aliases_are_protected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "tasks"
            root.mkdir()
            external = Path(directory) / "external"
            external.mkdir()
            (external / "task.json").write_text('{"id":"linked"}', encoding="utf-8")
            source = external / "reference.c"
            source.write_text("keep source", encoding="utf-8")
            dangling_target = Path(directory) / "missing.c"
            try:
                (root / "linked").symlink_to(external, target_is_directory=True)
                (external / "alias.c").symlink_to(dangling_target)
            except OSError:
                self.skipTest("Symbolic link creation requires OS support or privileges")
            for output in (source, root / "linked/reference.c", root / "linked/alias.c"):
                args = cli.build_parser().parse_args(["run", "--tasks-root", str(root),
                    "--model", "mock", "--output", str(output)])
                with self.subTest(output=output), patch.object(cli.LLMClient, "generate_solution") as generate:
                    with self.assertRaisesRegex(ValueError, "benchmark inputs"):
                        cli.cmd_run(args)
                    generate.assert_not_called()
            self.assertEqual(source.read_text(), "keep source")
            self.assertFalse(dangling_target.exists())
