import argparse
import copy
import csv
import json
import math
import os
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from aibenchmark_esw import __version__
from aibenchmark_esw.dataset import DatasetLoader, validate_task_assets
from aibenchmark_esw.errors import error_diagnostic, redact
from aibenchmark_esw.evaluation import evaluate_task, failed_evaluation
from aibenchmark_esw.llm.client import (
    LLMClient,
    is_fatal_provider_error,
    is_transient_provider_error,
)
from aibenchmark_esw.metrics.aggregation import aggregate_runs, render_aggregation
from aibenchmark_esw.metrics.comparison import compare_runs, render_comparison
from aibenchmark_esw.metrics.junit import render_junit
from aibenchmark_esw.metrics.reporter import BenchmarkReporter
from aibenchmark_esw.metrics.text import csv_safe_row
from aibenchmark_esw.models import TaskConfig
from aibenchmark_esw.output_paths import sample_checkpoint_roots, validate_output_paths
from aibenchmark_esw.provenance import collect_run_metadata, text_sha256
from aibenchmark_esw.reference_cache import ReferenceCache
from aibenchmark_esw.report_io import atomic_write_json, atomic_write_text
from aibenchmark_esw.resources import data_root
from aibenchmark_esw.sandbox.executor import ExecutionSandbox
from aibenchmark_esw.sandbox.static_analyzer import StaticAnalyzer


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def parse_args(self, args=None, namespace=None):
        tokens = sys.argv[1:] if args is None else args
        parsed = super().parse_args(tokens, namespace)
        parsed._explicit_options = {str(token).split("=", 1)[0] for token in tokens if str(token).startswith("--")}
        return parsed


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def _nonnegative_float(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return number


def _retries(value):
    number = int(value)
    if not 0 <= number <= 10:
        raise argparse.ArgumentTypeError("must be between 0 and 10")
    return number


def _backoff(value):
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 60:
        raise argparse.ArgumentTypeError("must be between 0 and 60")
    return number


def _temperature(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 2:
        raise argparse.ArgumentTypeError("must be a finite number between 0 and 2")
    return number


def _pass_k(value):
    try:
        items = [int(item.strip()) for item in value.split(',')]
    except ValueError as error:
        raise argparse.ArgumentTypeError('must be a comma-separated list of positive integers') from error
    if not items or any(item < 1 for item in items) or len(set(items)) != len(items):
        raise argparse.ArgumentTypeError('must contain distinct positive integers')
    return items


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="aibenchmark-esw",
        description="AIBenchMark-ESW: Open-Source Embedded AI Coding Benchmark Framework",
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # Command: list
    list_p = subparsers.add_parser("list", help="List available benchmark tasks")
    list_p.add_argument("--tier", type=int, choices=[1, 2, 3, 4], help="Filter tasks by tier")
    list_p.add_argument("--format", choices=["text", "json", "csv"], default="text", help="Output format")

    validate_p = subparsers.add_parser("validate", help="Check required task files without compilation or API calls")
    validate_p.add_argument("--tier", type=int, choices=[1, 2, 3, 4], help="Validate tasks in this tier")
    validate_p.add_argument("--tasks", type=str, help="Comma-separated task IDs to validate")

    # Command: eval (local solution evaluation)
    eval_p = subparsers.add_parser("eval", help="Evaluate a local solution or reference implementation")
    eval_p.add_argument("--task", type=str, required=True, help="Task ID (e.g. tier1_ring_buffer)")
    input_group = eval_p.add_mutually_exclusive_group()
    input_group.add_argument("--solution", type=str, help="Path to C solution file")
    input_group.add_argument("--reference", action="store_true", help="Evaluate the built-in reference solution")
    eval_p.add_argument("--output", type=Path, help="Save evaluation JSON with reproducibility metadata")
    eval_p.add_argument("--compiler", type=str, help="Custom C compiler executable path")
    eval_p.add_argument("--allow-standard-fallback", action="store_true",
                        help="Allow MSVC to evaluate C99 tasks as C11; recorded in results")

    # Command: run (LLM or baseline benchmark)
    run_p = subparsers.add_parser("run", help="Run benchmark across tasks using an LLM or reference baseline")
    run_p.add_argument("--model", type=str, default="baseline", help="Provider/model ID available to your account, or 'baseline'")
    run_p.add_argument("--tier", type=int, choices=[1, 2, 3, 4], help="Run only tasks in this tier")
    run_p.add_argument("--tasks", type=str, help="Comma-separated task IDs to evaluate")
    run_p.add_argument("--output", type=str, help="Save JSON progress after every task and on interruption")
    run_p.add_argument("--compiler", type=str, help="Custom C compiler executable path")
    run_p.add_argument("--temperature", type=_temperature,
                       help="Optional provider-supported temperature; omitted by default")
    run_p.add_argument("--max-tokens", type=_positive_int, help="Maximum generation tokens per task")
    run_p.add_argument("--request-timeout", type=_positive_float, default=60.0,
                       help="Provider request timeout in seconds (default: 60)")
    run_p.add_argument("--save-solutions", type=Path,
                       help="Directory for extracted candidate C files, for local replay")
    run_p.add_argument("--allow-standard-fallback", action="store_true",
                       help="Allow MSVC to evaluate C99 tasks as C11; recorded in results")
    run_p.add_argument("--resume", type=Path, help="Resume pending tasks from a compatible checkpoint")
    run_p.add_argument("--jobs", type=_positive_int, default=1, help="Maximum concurrent task evaluations")
    run_p.add_argument("--preflight", action="store_true", help="Check tools and references before generation")
    run_p.add_argument("--max-retries", type=_retries, default=0)
    run_p.add_argument("--retry-backoff", type=_backoff, default=1.0)
    run_p.add_argument("--prompt-strategy", choices=["single", "plan"], default="single")
    run_p.add_argument("--multi-turn", dest="prompt_strategy", action="store_const", const="plan")
    run_p.add_argument('--repair-turns', type=_retries, default=0, help='Maximum compile-error repair turns (0..10; default 0)')
    run_p.add_argument('--api-key-env', help='Environment variable containing the provider key; only the variable name is recorded')
    run_p.add_argument("--review-turn", action="store_true")
    run_p.add_argument("--system-prompt-file", type=Path, help="UTF-8 system prompt override")
    run_p.add_argument("--dry-run", action="store_true", help="Validate inputs and estimate token/cost bounds without requests or compilation")
    run_p.add_argument("--input-cost-per-million", type=_nonnegative_float, help="Custom input token price in USD per million")
    run_p.add_argument("--output-cost-per-million", type=_nonnegative_float, help="Custom output token price in USD per million")
    run_p.add_argument("--max-cost-usd", type=_nonnegative_float, help="Shared conservative request budget; requires --max-tokens and known pricing")
    run_p.add_argument("--samples", type=_positive_int, default=1, help="Independent full runs per task")
    run_p.add_argument("--pass-k", type=_pass_k, help="Comma-separated pass@k values, each <= --samples")
    run_p.add_argument("--variant-seed", type=int, help="Deterministic task variant seed")
    run_p.add_argument("--heldout-tests", type=Path, help="Private per-task tests root; excluded from prompts")

    # Command: report
    report_p = subparsers.add_parser("report", help="Generate report from evaluation JSON")
    report_p.add_argument("--results", type=str, required=True, help="Path to results JSON file")
    report_p.add_argument("--format", choices=["cli", "markdown", "csv", "junit", "html", "sarif", 'github-summary'], default="cli", help="Output format")
    report_p.add_argument('--source-root', type=Path, help='Repository root for verified SARIF candidate sources')
    report_p.add_argument('--source-mapping', type=Path, help='JSON mapping of task or task:sample IDs to persistent candidate paths')
    report_p.add_argument("--output", type=Path)
    schema_p = subparsers.add_parser("validate-report", help="Validate report structure and cross-field consistency offline")
    schema_p.add_argument("results", type=Path, nargs="?")
    schema_p.add_argument("--schema", action="store_true", help="Print the portable JSON Schema")

    compare_p = subparsers.add_parser("compare", help="Compare saved model runs without API calls")
    compare_p.add_argument("--results", nargs="+", type=Path, required=True, help="Two or more saved JSON reports")
    compare_p.add_argument("--format", choices=["cli", "markdown", "csv", "csv-long", "html", "junit", "json"], default="markdown")
    compare_p.add_argument("--output", type=Path, help="Save the comparison to a file")
    compare_p.add_argument("--baseline-model", help="Baseline model for JUnit regression assertions")
    compare_p.add_argument("--regression-threshold", type=_nonnegative_float, default=0.0)
    compare_p.add_argument('--fail-on-regression', action='store_true', help='Save evidence, then exit 3 on a measured regression')

    aggregate_p = subparsers.add_parser("aggregate", help="Summarize independent repeated runs offline")
    aggregate_p.add_argument("--results", nargs="+", type=Path, required=True)
    aggregate_p.add_argument("--format", choices=["cli", "markdown", "json", "csv", "html"], default="markdown")
    aggregate_p.add_argument("--output", type=Path)
    trend_p = subparsers.add_parser("trend", help="Track chronological saved runs within compatible fingerprint groups")
    trend_p.add_argument("--results", nargs="+", type=Path, required=True)
    trend_p.add_argument("--format", choices=["cli", "markdown", "json", "csv", "html"], default="markdown")
    trend_p.add_argument("--regression-threshold", type=_nonnegative_float, default=0.0)
    trend_p.add_argument('--fail-on-regression', action='store_true', help='Save evidence, then exit 3 on a measured regression')
    trend_p.add_argument("--output", type=Path)
    for export_p in (report_p, compare_p, aggregate_p, trend_p):
        export_p.add_argument("--quiet", action="store_true", help="Print only the saved path when using --output")
    replay_p = subparsers.add_parser("replay", help="Re-evaluate saved candidates offline with fresh evaluator provenance")
    replay_p.add_argument("--results", type=Path, required=True)
    replay_p.add_argument("--solutions", "--solutions-dir", dest="solutions", type=Path, required=True)
    replay_p.add_argument("--output", type=Path, required=True)
    replay_p.add_argument("--jobs", type=_positive_int, default=1)
    replay_p.add_argument("--heldout-tests", type=Path, help="Original private test overlay, if recorded")
    replay_p.add_argument("--regrade", action="store_true", help="Grade against the selected unvaried dataset instead of the recorded task contract")
    doctor_p = subparsers.add_parser("doctor", help="Check local tools without provider requests")
    doctor_p.add_argument("--check-references", action="store_true")
    doctor_p.add_argument("--tier", type=int, choices=[1, 2, 3, 4])
    doctor_p.add_argument("--tasks", type=str)
    doctor_p.add_argument("--output", type=Path, help="Save the readiness report as JSON, including failed checks")
    mutation_p = subparsers.add_parser("mutations", help="Verify reviewed faulty candidates are rejected")
    mutation_p.add_argument("--tier", type=int, choices=[1, 2, 3, 4])
    mutation_p.add_argument("--tasks", type=str)
    mutation_p.add_argument("--output", type=Path)
    mutation_p.add_argument("--auto", action="store_true", help="Generate bounded operator mutants in addition to reviewed faults")
    mutation_p.add_argument("--max-mutants", type=_positive_int, default=20)
    mutation_p.add_argument("--jobs", type=_positive_int, default=1, help='Maximum concurrent mutants within each task')
    mutation_p.add_argument("--min-score", type=_nonnegative_float, default=1.0)
    for command in (doctor_p, mutation_p, replay_p):
        command.add_argument("--compiler", type=str)
        command.add_argument("--allow-standard-fallback", action="store_true")
    for command in (run_p, eval_p, doctor_p, mutation_p, replay_p):
        command.add_argument("--target", help="Additional avr, arm, riscv32 or riscv64 target object")
        command.add_argument("--cross-compiler", help="Cross compiler executable (host tests retain --compiler)")
        command.add_argument("--compile-timeout", type=_positive_float, default=30.0)
        command.add_argument("--max-output-bytes", type=_positive_int, default=1048576)
        command.add_argument("--isolation", choices=["native", "process", "container", "bwrap"], default="native")
        command.add_argument("--container-engine", help="Docker or Podman executable")
        command.add_argument("--container-image", default="gcc:14", help="Compiler-equipped container image")
        command.add_argument("--hardening", choices=["auto", "off", "required"], default="auto", help="Native exploit-mitigation policy; cross-target footprints retain freestanding flags")
        command.add_argument("--stack-usage", action="store_true", help="Collect optional compiler per-function stack evidence without changing scores")
        command.add_argument("--warnings", action="store_true", help="Score compiler warnings as additional safety findings")
        if command is not mutation_p:
            command.add_argument("--static-analysis-timeout", type=_positive_float, default=30.0)
            command.add_argument("--extended-safety-rules", action="store_true")
        command.add_argument("--memory-limit-bytes", type=_positive_int)
        command.add_argument("--sanitizers", default="", help="Comma-separated address,undefined; requires GCC/Clang")
    for command in (run_p, eval_p, replay_p):
        verbosity = command.add_mutually_exclusive_group()
        verbosity.add_argument("--quiet", action="store_true", help="Show final summary only")
        verbosity.add_argument("--verbose", action="store_true", help="Show full task diagnostics on stderr")
        command.add_argument("--junit-output", type=Path)
    for command in (list_p, eval_p, run_p, validate_p, doctor_p, mutation_p):
        command.add_argument("--category", type=str)

    for command in (list_p, eval_p, run_p, validate_p, doctor_p, mutation_p, compare_p, aggregate_p, replay_p, trend_p):
        command.add_argument("--tasks-root", type=Path,
                             help="Directory containing task folders (defaults to bundled tasks)")

    return parser


def _new_executor(args):
    sanitizers = getattr(args, "sanitizers", "")
    if isinstance(sanitizers, str):
        sanitizers = tuple(item.strip() for item in sanitizers.split(",") if item.strip())
    return ExecutionSandbox(compiler_path=getattr(args, "compiler", None),
        allow_standard_fallback=getattr(args, "allow_standard_fallback", False),
        compile_timeout_seconds=getattr(args, "compile_timeout", 30),
        max_output_bytes=getattr(args, "max_output_bytes", 1048576),
        isolation=getattr(args, "isolation", "native"),
        memory_limit_bytes=getattr(args, "memory_limit_bytes", None), sanitizers=sanitizers,
        target=getattr(args, "target", None), cross_compiler=getattr(args, "cross_compiler", None),
        warnings=getattr(args, "warnings", False), container_engine=getattr(args, "container_engine", None),
        container_image=getattr(args, "container_image", "gcc:14"), hardening=getattr(args, "hardening", "auto"),
        stack_usage=getattr(args, "stack_usage", False))


def _new_analyzer(args):
    return StaticAnalyzer(cppcheck_cmd="cppcheck" if getattr(args, "isolation", "native") == "container"
                          and os.environ.get("AIBENCHMARK_ESW_CPPCHECK") is None else None,
                          timeout_seconds=getattr(args, "static_analysis_timeout", 30.0),
                          extended_rules=getattr(args, "extended_safety_rules", False),
                          max_output_bytes=getattr(args, "max_output_bytes", 1048576))


def _target_task(task: TaskConfig, args) -> TaskConfig:
    target = getattr(args, "target", None)
    if target:
        limits = task.target_limits.get(target) or task.target_limits.get(target.split(":")[-1])
        if limits is not None:
            return replace(task, limits=limits)
    return task


def _new_client(args, *, offline=False):
    key_env = None if offline else getattr(args, 'api_key_env', None)
    api_key = os.environ.get(key_env) if key_env else None
    if key_env and not api_key:
        raise ValueError(f'Provider key environment variable is empty: {key_env}')
    return LLMClient(model_name=args.model, temperature=getattr(args, "temperature", None),
        api_key=api_key, repair_turns=getattr(args, 'repair_turns', 0),
        max_tokens=getattr(args, "max_tokens", None), request_timeout=getattr(args, "request_timeout", 60),
        max_retries=getattr(args, "max_retries", 0), retry_backoff_seconds=getattr(args, "retry_backoff", 1),
        prompt_strategy=getattr(args, "prompt_strategy", "single"), review_turn=getattr(args, "review_turn", False),
        input_cost_per_million=getattr(args, "input_cost_per_million", None),
        output_cost_per_million=getattr(args, "output_cost_per_million", None),
        budget=getattr(args, "_budget_guard", None))


def _benchmark_roots(args=None):
    dataset_roots = [data_root() / 'tasks']
    for name in ('tasks_root', 'heldout_tests'):
        if args is not None and getattr(args, name, None) is not None:
            dataset_roots.append(Path(getattr(args, name)))
    roots = dataset_roots + [data_root() / 'third_party' / 'unity', Path(__file__).resolve().parent]
    return roots + [child for root in dataset_roots if root.is_dir()
                    for child in root.iterdir() if child.is_dir()]


def _task_headers(task):
    return '\n'.join(f'// --- {header.name} ---\n{header.read_text(encoding="utf-8")}'
                     for header in sorted((task.task_dir / 'include').glob('*.h')))


def _show_load_errors(loader):
    for path, error in loader.load_errors.items():
        print(f"Error: Invalid task at {path}: {error}", file=sys.stderr)


def _write_junit(args, results, model, metadata):
    if getattr(args, "junit_output", None):
        atomic_write_text(args.junit_output, render_junit(results, model, metadata))


def _task_diagnostics(args, result):
    if result.error_log:
        print(f"[{result.task_id}] {result.error_log}", file=sys.stderr)
    if getattr(args, "verbose", False) and result.test_result.output and result.test_result.output != result.error_log:
        print(f"[{result.task_id}] Test output:\n{result.test_result.output}", file=sys.stderr)


def cmd_list(args: argparse.Namespace) -> int:
    loader = DatasetLoader(getattr(args, "tasks_root", None), strict=False)
    _show_load_errors(loader)
    tasks = loader.list_tasks(tier=args.tier, category=getattr(args, "category", None))
    status = 1 if loader.load_errors else 0
    format_name = getattr(args, "format", "text")
    if format_name != "text":
        fields = ("id", "name", "tier", "category", "target_standard")
        rows = [{field: getattr(task, field) for field in fields} for task in tasks]
        if format_name == "json":
            print(json.dumps(rows, indent=2))
        else:
            print(",".join(fields))
            # Quote strings so names containing either CR or LF survive CSV parsing.
            writer = csv.DictWriter(sys.stdout, fieldnames=fields, lineterminator="\n",
                                    quoting=csv.QUOTE_NONNUMERIC)
            writer.writerows(csv_safe_row(row) for row in rows)
        return status
    print("=" * 80)
    print(f" AIBenchMark-ESW Tasks (Total: {len(tasks)})")
    print("=" * 80)
    print(f"{'Tier':<6} {'Task ID':<24} {'Category':<20} {'Standard':<10} {'Name'}")
    print("-" * 80)
    for t in tasks:
        print(f"Tier {t.tier:<2} {t.id:<24} {t.category:<20} {t.target_standard:<10} {t.name}")
    print("=" * 80)
    return status


def cmd_eval(args: argparse.Namespace) -> int:
    loader = DatasetLoader(getattr(args, "tasks_root", None))
    task = loader.get_task(args.task)
    if not task:
        print(f"Error: Task '{args.task}' not found.", file=sys.stderr)
        return 1
    task = _target_task(task, args)
    if getattr(args, "category", None) is not None and args.category != task.category:
        print(f"Error: Task '{args.task}' is outside category {args.category}", file=sys.stderr)
        return 1

    output = getattr(args, "output", None)
    validate_output_paths([output, getattr(args, "junit_output", None)], protected_files=[args.solution] if args.solution else [],
                          protected_roots=_input_roots(loader))
    asset_errors = validate_task_assets(task)
    if asset_errors:
        model = "golden_reference" if args.reference else "local_solution" if args.solution else "starter_stub"
        result = failed_evaluation(task, model, "Task asset validation failed: " + "; ".join(asset_errors))
        asset_metadata = collect_run_metadata([task], static_analyzer=_new_analyzer(args))
        asset_metadata.update(run_status="completed", selected_tasks=[task.id], pending_tasks=[])
        _save_checkpoint(output, [result], model, asset_metadata)
        _write_junit(args, [result], model, asset_metadata)
        print(BenchmarkReporter.generate_cli_table([result], model, asset_metadata))
        _task_diagnostics(args, result)
        return 1
    solution_code = None
    model_name = "local_solution"
    if args.reference:
        solution_code = loader.get_reference_solution(args.task)
        model_name = "golden_reference"
        if not solution_code:
            print(f"Error: Reference solution for '{args.task}' not found.", file=sys.stderr)
            return 1
    elif args.solution:
        sol_path = Path(args.solution)
        if not sol_path.is_file():
            print(f"Error: Solution file '{args.solution}' not found.", file=sys.stderr)
            return 1
        with open(sol_path, encoding="utf-8") as f:
            solution_code = f.read()
    else:
        # Default to starter code
        solution_code = loader.get_starter_code(args.task)
        model_name = "starter_stub"

    if not solution_code:
        print(f"Error: No solution available for '{args.task}'.", file=sys.stderr)
        return 1

    executor = _new_executor(args)
    analyzer = _new_analyzer(args)
    metadata = collect_run_metadata([task], executor, static_analyzer=analyzer) if output or getattr(args, "junit_output", None) else None
    if metadata is not None:
        metadata.update(run_status="running", pending_tasks=[task.id])
        pending = failed_evaluation(task, model_name, "Not evaluated: evaluation has not finished")
        _attach_provenance(pending, metadata, task.id, solution_code)
        _save_checkpoint(output, [pending], model_name, metadata)
    interrupted = False
    try:
        result = evaluate_task(task, solution_code, loader.get_reference_solution(task.id),
                               model_name, executor, analyzer)
    except KeyboardInterrupt:
        result = failed_evaluation(task, model_name, "Evaluation interrupted by user")
        interrupted = True
    except Exception as error:
        result = failed_evaluation(task, model_name, error_diagnostic(error))
    if metadata is not None:
        metadata.update(run_status="interrupted" if interrupted else "completed",
                        pending_tasks=[task.id] if interrupted else [])
        _attach_provenance(result, metadata, task.id, solution_code)
        if getattr(args, 'solution', None):
            assert result.provenance is not None
            result.provenance['candidate_source'] = str(Path(args.solution).resolve())
            result.provenance['candidate_basename'] = Path(task.entry_file).name
        _save_checkpoint(output, [result], model_name, metadata)
    print(BenchmarkReporter.generate_cli_table([result], model_name=model_name, metadata=metadata))
    _task_diagnostics(args, result)
    _write_junit(args, [result], model_name, metadata)
    if output:
        print(f"\nResults successfully saved to: {output}")
    return 130 if interrupted else 0 if result.test_result.passed and not result.error_log else 1


def _attach_provenance(result, metadata, task_id, solution_code=None, messages=None):
    result.footprint_target = ((metadata.get("compiler") or {}).get("target") or {}).get("target", "host")
    if result.stack_usage is None and (metadata.get('execution_settings') or {}).get('stack_usage'):
        from aibenchmark_esw.sandbox.stack_usage import unavailable_stack_usage
        result.stack_usage = {role: unavailable_stack_usage('Not evaluated', {'target': result.footprint_target})
                              for role in ('candidate', 'reference')}
    result.provenance = {**(result.provenance or {}),
        "task_sha256": metadata["task_fingerprints"][task_id],
        "candidate_sha256": text_sha256(solution_code) if solution_code else None,
        "prompt_sha256": text_sha256(json.dumps(messages, sort_keys=True, ensure_ascii=False)) if messages else None,
    }


def _save_checkpoint(output, results, model_name, metadata):
    if output:
        atomic_write_json(output, BenchmarkReporter.to_json_dict(results, model_name, metadata))


def _input_roots(loader):
    # A discovered task folder may itself link outside the dataset root.
    return [loader.tasks_root, *(task.task_dir for task in loader.list_tasks()),
            data_root() / "third_party" / "unity", Path(__file__).resolve().parent]


def _select_tasks(loader, args):
    tasks = loader.list_tasks(tier=getattr(args, "tier", None), category=getattr(args, "category", None))
    if args.tasks is not None:
        selected_ids = [item.strip() for item in args.tasks.split(",")]
        if any(not item for item in selected_ids) or len(set(selected_ids)) != len(selected_ids):
            print("Error: --tasks must contain distinct, nonempty task IDs.", file=sys.stderr)
            return None
        unknown = [item for item in selected_ids if loader.get_task(item) is None]
        if unknown:
            print(f"Error: Unknown task IDs: {', '.join(unknown)}", file=sys.stderr)
            return None
        conflicts = [item for item in selected_ids
                     if args.tier is not None and loader.get_task(item).tier != args.tier]
        if conflicts:
            print(f"Error: Requested tasks outside --tier {args.tier}: {', '.join(conflicts)}", file=sys.stderr)
            return None
        tasks = [task for task in tasks if task.id in selected_ids]
        category_conflicts = [item for item in selected_ids if getattr(args, "category", None) is not None
                              and loader.get_task(item).category != args.category]
        if category_conflicts:
            print(f"Error: Requested tasks outside --category {args.category}: {', '.join(category_conflicts)}", file=sys.stderr)
            return None
    if not tasks:
        print("No matching tasks found.", file=sys.stderr)
        return None
    return tasks


def cmd_validate(args: argparse.Namespace) -> int:
    loader = DatasetLoader(getattr(args, "tasks_root", None), strict=False)
    _show_load_errors(loader)
    tasks = _select_tasks(loader, args)
    if not tasks:
        return 1
    failures = 0
    for task in tasks:
        errors = validate_task_assets(task)
        failures += bool(errors)
        print(f"[{'FAIL' if errors else 'PASS'}] {task.id}")
        for error in errors:
            print(f"  - {error}")
    print(f"Dataset structure: {len(tasks) - failures} passed, {failures} failed.")
    print("Use run --model baseline to check reference compilation, tests, and resource budgets.")
    return 1 if failures or loader.load_errors else 0


def _cmd_run_once(args: argparse.Namespace) -> int:
    from aibenchmark_esw.resume import (
        load_resume,
        merge_generation_history,
        validate_resume,
    )
    saved = load_resume(args) if getattr(args, "resume", None) else None
    loader = getattr(args, "_prepared_loader", None) or DatasetLoader(getattr(args, "tasks_root", None))
    tasks = _select_tasks(loader, args)
    if not tasks:
        return 1
    if saved:
        tasks = []
        for item in saved["metadata"]["selected_tasks"]:
            task = loader.get_task(item)
            if task is None:
                raise ValueError(f'Saved resume task is unavailable: {item}')
            tasks.append(task)
    tasks = [_target_task(task, args) for task in tasks]
    solution_directory = getattr(args, "save_solutions", None)
    solution_paths = [] if solution_directory is None else [
        Path(solution_directory) / f"{task.id}{suffix}" for task in tasks for suffix in (".c", ".truncated.c")]
    system_file = getattr(args, "system_prompt_file", None)
    validate_output_paths([args.output, getattr(args, "junit_output", None), *solution_paths],
                          protected_files=[system_file] if system_file else [],
                          protected_roots=_input_roots(loader) + ([args.heldout_tests] if getattr(args, "heldout_tests", None) else []))
    system_prompt = Path(system_file).read_text(encoding="utf-8") if system_file else None
    if system_prompt is not None and not system_prompt.strip():
        raise ValueError("System prompt file must not be empty")
    if getattr(args, "dry_run", False):
        return _dry_run(args, loader, tasks, system_prompt)
    executor, analyzer = _new_executor(args), _new_analyzer(args)
    cancelled = threading.Event()
    executor.cancel_event = cancelled
    client = _new_client(args) if args.model != "baseline" else None
    settings = None if client is None else {**client.settings(),
        "system_prompt_sha256": text_sha256(system_prompt) if system_prompt is not None else None}
    metadata = collect_run_metadata(tasks, executor, settings, analyzer)
    if getattr(args, "_variant_evidence", None) is not None:
        metadata["contamination_controls"] = args._variant_evidence
    option_names = ("compiler", "allow_standard_fallback", "compile_timeout", "max_output_bytes",
                    "isolation", "memory_limit_bytes", "sanitizers", "save_solutions", "tasks_root", "system_prompt_file",
                    "target", "cross_compiler", "warnings", "hardening", "stack_usage", "container_engine", "container_image",
                    "static_analysis_timeout", "extended_safety_rules", "max_cost_usd",
                    "input_cost_per_million", "output_cost_per_million", "variant_seed", "heldout_tests", "api_key_env")
    metadata["run_options"] = {name: getattr(args, name, None) for name in option_names}
    metadata["run_options"]["compiler"] = executor.compiler_path
    metadata["run_options"].update(allow_standard_fallback=executor.allow_standard_fallback,
        compile_timeout=executor.compile_timeout_seconds, max_output_bytes=executor.max_output_bytes,
        isolation=executor.isolation, memory_limit_bytes=executor.memory_limit_bytes, sanitizers=list(executor.sanitizers))
    for name in ("save_solutions", "tasks_root", "system_prompt_file", "heldout_tests"):
        if metadata["run_options"][name] is not None:
            metadata["run_options"][name] = str(Path(metadata["run_options"][name]).resolve())
    if saved:
        validate_resume(saved, metadata, tasks)
        by_id = {result.task_id: result for result in BenchmarkReporter.from_json_dict(saved)}
        results = [by_id[task.id] for task in tasks]
        pending = {i for i, task in enumerate(tasks) if task.id in saved["metadata"]["pending_tasks"]}
        metadata = copy.deepcopy(saved["metadata"])
        metadata.setdefault("run_options", {})["max_cost_usd"] = getattr(args, "max_cost_usd", None)
        metadata.setdefault("resumed_at_utc", []).append(datetime.now(timezone.utc).isoformat())
    else:
        results = [failed_evaluation(task, args.model, "Not evaluated: run has not reached this task") for task in tasks]
        pending = set(range(len(tasks)))
        for task, result in zip(tasks, results):
            _attach_provenance(result, metadata, task.id)
    cache = ReferenceCache()
    if getattr(args, "preflight", False):
        from aibenchmark_esw.doctor import run_doctor
        readiness = run_doctor(tasks, loader, executor, True, cache, analyzer)
        if not readiness["passed"]:
            for check in readiness["checks"]:
                if not check["passed"]:
                    print(f"Preflight: {check['name']}: {check['detail']}", file=sys.stderr)
            return 1
    if solution_directory is not None:
        Path(solution_directory).mkdir(parents=True, exist_ok=True)
    quiet = getattr(args, "quiet", False)
    if not quiet:
        print(f"Starting AIBenchMark-ESW run on {len(tasks)} tasks using model '{args.model}'...")
    def checkpoint(status):
        metadata.update(run_status=status, pending_tasks=[task.id for i, task in enumerate(tasks) if i in pending])
        if getattr(args, "_budget_guard", None) is not None:
            metadata["cost_budget"] = args._budget_guard.snapshot()
        _save_checkpoint(args.output, results, args.model, metadata)
        callback = getattr(args, "_sample_checkpoint_callback", None)
        if callback is not None:
            callback(BenchmarkReporter.to_json_dict(results, args.model, metadata))
    checkpoint("running" if pending else "completed")

    def work(index):
        task = tasks[index]
        llm = _new_client(args) if client is not None else None
        if llm is not None:
            llm.cancel_event = cancelled
        solution_code = messages = None
        state, generating = "done", False
        try:
            if cancelled.is_set():
                raise InterruptedError("Run cancelled")
            errors = validate_task_assets(task)
            if errors:
                raise ValueError("Task asset validation failed: " + "; ".join(errors))
            reference = loader.get_reference_solution(task.id)
            if not reference:
                raise ValueError("Missing reference implementation")
            if llm is None:
                solution_code = reference
            else:
                headers = _task_headers(task)
                messages = llm.build_prompt(task.prompt, headers, loader.get_starter_code(task.id) or "",
                    target_standard=task.target_standard, prompt_overrides=task.prompt_overrides,
                    system_prompt=system_prompt)
                generating = True
                solution_code = llm.generate_solution(messages)
                generating = False
                if not solution_code:
                    raise ValueError("Model returned an empty implementation")
            if solution_directory is not None:
                atomic_write_text(Path(solution_directory) / f"{task.id}.c", solution_code)
            result = evaluate_task(task, solution_code, reference, args.model, executor,
                                   _new_analyzer(args), reference_cache=cache)
            for _ in range(llm.repair_turns if llm is not None else 0):
                assert llm is not None
                if result.compiled:
                    break
                generating = True
                solution_code = llm.repair_solution(redact(result.error_log or result.test_result.output, (llm.api_key,)))
                generating = False
                if not solution_code:
                    raise ValueError('Model returned an empty repair implementation')
                if solution_directory is not None:
                    atomic_write_text(Path(solution_directory) / f'{task.id}.c', solution_code)
                result = evaluate_task(task, solution_code, reference, args.model, executor,
                                       _new_analyzer(args), reference_cache=cache)
        except (KeyboardInterrupt, InterruptedError):
            result = failed_evaluation(task, args.model, "Evaluation interrupted by user")
            state = "interrupted"
        except Exception as error:
            result = failed_evaluation(task, args.model, error_diagnostic(error, (llm.api_key,) if llm else ()))
            if generating:
                state = ('fatal' if is_fatal_provider_error(error) else 'transient'
                         if is_transient_provider_error(error) else 'generation_failure')
            if llm and llm.last_generation and llm.last_generation.get("partial_response") and solution_directory is not None:
                atomic_write_text(Path(solution_directory) / f"{task.id}.truncated.c",
                                  llm.extract_c_code(llm.last_generation["partial_response"]))
        if llm is not None:
            result.generation = merge_generation_history(results[index].generation, llm.last_generation)
            if solution_code and result.generation:
                from aibenchmark_esw.task_variants import reference_similarity
                if reference_similarity(solution_code, reference):
                    result.generation["reference_similarity_warning"] = "Candidate exactly matches normalized reference tokens; this is not proof of training contamination"
            if llm.last_generation:
                messages = llm.last_generation.get("request_messages", messages)
        _attach_provenance(result, metadata, task.id, solution_code, messages)
        if solution_directory and solution_code:
            assert result.provenance is not None
            result.provenance['candidate_source'] = str((Path(solution_directory) / f'{task.id}.c').resolve())
            result.provenance['candidate_basename'] = Path(task.entry_file).name
        return index, result, state

    interrupted = aborted = False
    failure_streak = 0
    generation_failures = attempts = 0
    retryable_streak = set()
    def accept(outcome):
        nonlocal interrupted, aborted, failure_streak, generation_failures, attempts
        index, result, state = outcome
        if cancelled.is_set() and state == "done" and not result.test_result.completed:
            state = "interrupted"
        results[index] = result
        attempts += 1
        generation_failures += state in ("fatal", "generation_failure", "transient")
        if state in ('generation_failure', 'transient'):
            retryable_streak.add(index)
        elif state != "fatal":
            retryable_streak.clear()
        failure_streak = failure_streak + 1 if state in ('generation_failure', 'transient') else 0
        interrupted |= state == "interrupted" and not aborted
        aborted |= state == "fatal" or failure_streak >= 3
        if aborted:
            pending.update(retryable_streak)
        if state not in ("interrupted", "fatal", "transient") and not (state == "generation_failure" and aborted):
            pending.discard(index)
        if interrupted or aborted:
            cancelled.set()
        checkpoint("interrupted" if interrupted else "aborted" if aborted else "running" if pending else "completed")
        _task_diagnostics(args, result)
        if not quiet:
            status = "PASS" if result.test_result.passed and not result.error_log else "FAIL"
            print(f"[{result.task_id}] {status} - Score: {result.scores.total_score:.1f}")

    indices = sorted(pending)
    jobs = getattr(args, "jobs", 1)
    if jobs == 1:
        for index in indices:
            accept(work(index))
            if interrupted or aborted:
                break
    else:
        pool = ThreadPoolExecutor(max_workers=jobs)
        active: dict = {}
        remaining = iter(indices)
        def fill():
            while not cancelled.is_set() and len(active) < jobs:
                index = next(remaining, None)
                if index is None:
                    break
                active[pool.submit(work, index)] = index
        try:
            fill()
            while active:
                finished, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in finished:
                    active.pop(future)
                    accept(future.result())
                fill()
        except KeyboardInterrupt:
            interrupted = True
            cancelled.set()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            for future in active:
                if not future.cancelled():
                    accept(future.result())
    if attempts and attempts == generation_failures and not interrupted:
        aborted = True
        # Failed provider requests are retryable pending slots on resume.
        pending.update(i for i in indices if not results[i].test_result.completed)
    aborted |= bool(pending) and not interrupted
    checkpoint("interrupted" if interrupted else "aborted" if aborted else "completed")
    print("\n" + BenchmarkReporter.generate_cli_table(results, model_name=args.model, metadata=metadata))
    _write_junit(args, results, args.model, metadata)
    if args.output and not quiet:
        print(f"\nResults successfully saved to: {args.output}")
    return 130 if interrupted else 1 if aborted or pending else 0 if all(
        result.test_result.passed and not result.error_log for result in results) else 1


def _dry_run(args, loader, tasks, system_prompt):
    from aibenchmark_esw.llm.costs import pricing, token_upper_bound
    client = _new_client(args, offline=True)
    try:
        import litellm as provider
    except ImportError:
        provider = None
    prices = pricing(provider, args.model, getattr(args, "input_cost_per_million", None),
                     getattr(args, "output_cost_per_million", None))
    turns = 1 + (getattr(args, "prompt_strategy", "single") == "plan") + bool(getattr(args, "review_turn", False)) + getattr(args, 'repair_turns', 0)
    rows = []
    for task in tasks:
        errors = validate_task_assets(task)
        if errors:
            raise ValueError(f"{task.id}: " + "; ".join(errors))
        headers = _task_headers(task)
        prompt = client.build_prompt(task.prompt, headers, loader.get_starter_code(task.id) or "",
            target_standard=task.target_standard, prompt_overrides=task.prompt_overrides, system_prompt=system_prompt)
        input_bound = token_upper_bound(prompt)
        maximum = getattr(args, "max_tokens", None)
        # Later turns include preceding generated text. Bound conservatively by
        # 16 UTF-8 bytes/token plus instruction/framing overhead per turn.
        all_input = (sum(input_bound + index * (maximum * 16 + 1024) for index in range(turns))
                     if maximum is not None else None)
        attempts = getattr(args, "max_retries", 0) + 1
        count = getattr(args, "samples", 1)
        estimate = ((all_input * prices["input_per_token"] + turns * maximum * prices["output_per_token"])
                    * attempts * count if prices is not None and maximum is not None else None)
        rows.append({"task_id": task.id, "prompt_token_upper_bound": input_bound,
                     "maximum_output_tokens_per_turn": maximum, "turns": turns,
                     "maximum_attempts_per_turn": attempts, "samples": count,
                     "estimated_cost_upper_usd": estimate})
    payload = {"mode": "dry-run", "model": args.model, "tasks": rows, "pricing": prices,
               'pricing_note': None if prices else 'Pricing unavailable; install the llm extra or provide both custom prices',
               "estimate_method": "conservative UTF-8 byte bounds; actual provider tokenization and billing may differ",
               "initial_prompt_token_upper_bound_total": sum(row["prompt_token_upper_bound"] for row in rows),
               "maximum_completion_tokens_total": sum(row["maximum_output_tokens_per_turn"] * row["turns"] *
                   row["maximum_attempts_per_turn"] * row["samples"] for row in rows)
                   if all(row["maximum_output_tokens_per_turn"] is not None for row in rows) else None,
               "estimated_total_upper_usd": sum(row["estimated_cost_upper_usd"] for row in rows)
                   if all(row["estimated_cost_upper_usd"] is not None for row in rows) else None}
    if args.output:
        if Path(args.output).exists() and Path(args.output).stat().st_size:
            raise ValueError('Dry-run output already exists; choose a new output path to preserve the checkpoint')
        atomic_write_json(args.output, payload)
    print(json.dumps(payload, indent=2))
    return 0


def cmd_run(args):
    from aibenchmark_esw.llm.costs import CostBudget
    from aibenchmark_esw.resume import load_resume
    from aibenchmark_esw.sampling import validate_pass_k
    if not hasattr(args, "samples"):
        args.samples = 1
    if getattr(args, "dry_run", False) and getattr(args, "resume", None):
        raise ValueError("--dry-run cannot replace a resume checkpoint; select tasks directly")
    saved = load_resume(args) if getattr(args, "resume", None) else None
    if saved and getattr(args, "junit_output", None):
        resume_inputs = [Path(args.resume)]
        if "sampling" in saved:
            resume_root = Path(str(args.resume) + ".samples")
            resume_inputs.extend(resume_root / f"sample-{index + 1:04d}.json"
                                 for index in range(saved["sampling"]["requested"]))
        # JSON output may intentionally update the checkpoint; JUnit must not.
        validate_output_paths([args.junit_output], protected_files=resume_inputs)
    if saved and "sampling" in saved:
        if "--samples" in args._explicit_options and args.samples != saved["sampling"]["requested"]:
            raise ValueError("Resume --samples conflicts with saved collection")
        args.samples = saved["sampling"]["requested"]
    if getattr(args, "pass_k", None) is not None:
        validate_pass_k(args.pass_k, args.samples)
    limit = getattr(args, "max_cost_usd", None)
    if limit is not None and not getattr(args, "dry_run", False):
        prior_budget = ((saved or {}).get("metadata") or {}).get("cost_budget") or {}
        spent = prior_budget.get("charged_usd", 0.0) + prior_budget.get("reserved_usd", 0.0)
        args._budget_guard = CostBudget(limit, spent)
    loader = DatasetLoader(getattr(args, "tasks_root", None))
    tasks = _select_tasks(loader, args)
    if not tasks:
        return 1
    args._sampling_task_ids = [task.id for task in tasks]
    if getattr(args, "variant_seed", None) is not None or getattr(args, "heldout_tests", None) is not None:
        from aibenchmark_esw.task_variants import prepare_task_variants
        with prepare_task_variants(tasks, getattr(args, "variant_seed", None), getattr(args, "heldout_tests", None)) as (prepared, evidence):
            transformed_loader = copy.copy(loader)
            transformed_loader._tasks = {task.id: task for task in prepared}
            args._prepared_loader = transformed_loader
            args._variant_evidence = evidence
            return _dispatch_run(args, saved)
    return _dispatch_run(args, saved)


def _dispatch_run(args, saved):
    return _run_samples(args, saved) if args.samples > 1 and not args.dry_run else _cmd_run_once(args)


def _run_samples(args, saved):
    from aibenchmark_esw.sampling import run_samples
    if saved:
        from aibenchmark_esw.resume import validate_resume
        loader = getattr(args, "_prepared_loader", None) or DatasetLoader(getattr(args, "tasks_root", None))
        tasks = []
        for task_id in saved["metadata"]["selected_tasks"]:
            task = loader.get_task(task_id)
            if task is None:
                raise ValueError(f"Saved sampling task is unavailable: {task_id}")
            tasks.append(_target_task(task, args))
        system_file = getattr(args, "system_prompt_file", None)
        system_prompt = Path(system_file).read_text(encoding="utf-8") if system_file else None
        client = _new_client(args) if args.model != "baseline" else None
        settings = None if client is None else {**client.settings(),
            "system_prompt_sha256": text_sha256(system_prompt) if system_prompt is not None else None}
        fresh = collect_run_metadata(tasks, _new_executor(args), settings, _new_analyzer(args))
        validate_resume(saved, fresh, tasks)
    return run_samples(args, saved, _cmd_run_once, _benchmark_roots(args))


def _print_export(args: argparse.Namespace, rendered: str, *, end: str = "\n") -> None:
    output = getattr(args, "output", None)
    if output and getattr(args, "quiet", False):
        print(f"Saved: {output}")
    else:
        sys.stdout.write(rendered + end)


def _trend_directory_reports(directory):
    from aibenchmark_esw.output_paths import input_files

    paths = sorted(path for path in input_files([directory]) if path.suffix.lower() == ".json")
    sidecars = {path.with_name(path.name + ".samples") for path in paths}
    return [path for path in paths if sidecars.isdisjoint(path.parents)]


def cmd_trend(args):
    from aibenchmark_esw.metrics.trend import render_trend, trend_runs
    directories = [path for path in args.results if path.is_dir()]
    validate_output_paths([args.output], protected_files=args.results,
                          protected_roots=_benchmark_roots(args) + directories +
                          sample_checkpoint_roots(args.results, args.output))
    paths = [file for path in args.results for file in
             (_trend_directory_reports(path) if path.is_dir() else [path]) if file.suffix.lower() == ".json"]
    if not paths:
        raise ValueError("Trend inputs contain no JSON reports")
    explicit_files = set(args.results) - set(directories)
    reports = []
    for path in paths:
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path}: {error}") from error
        try:
            if not isinstance(report, dict) or "model_name" not in report:
                raise ValueError("missing report model_name")
            BenchmarkReporter.from_json_dict(report)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
            message = f"{path}: not a benchmark report ({error})"
            if path in explicit_files:
                raise ValueError(message) from error
            print(f"Warning: {message}", file=sys.stderr)
        else:
            reports.append(report)
    if not reports:
        raise ValueError("Trend found no report inputs")
    summary = trend_runs(reports, args.regression_threshold)
    rendered = render_trend(summary, args.format)
    if args.output:
        atomic_write_text(args.output, rendered)
    _print_export(args, rendered)
    return 3 if getattr(args, 'fail_on_regression', False) and any(
        run['regressions'] for group in summary['groups'] for run in group['runs']) else 0


def cmd_replay(args):
    from aibenchmark_esw.replay import replay_candidates
    from aibenchmark_esw.task_variants import prepare_replay_tasks
    origin = json.loads(args.results.read_text(encoding="utf-8"))
    old_results = BenchmarkReporter.from_json_dict(origin)
    loader = DatasetLoader(getattr(args, "tasks_root", None))
    origin_metadata = origin.get('metadata') or {}
    tasks = []
    for task_id in origin_metadata.get('selected_tasks') or [result.task_id for result in old_results]:
        task = loader.get_task(task_id)
        if task is None:
            raise ValueError(f"Replay task not found: {task_id}")
        tasks.append(task)
    heldout = getattr(args, 'heldout_tests', None)
    regrade = getattr(args, 'regrade', False)
    validate_output_paths([args.output, args.junit_output], protected_roots=_input_roots(loader) + ([heldout] if heldout else []))
    with prepare_replay_tasks(tasks, origin_metadata.get('contamination_controls'),
                              heldout_tests=heldout, regrade=regrade) as prepared:
        report = replay_candidates(origin, args.solutions, [_target_task(task, args) for task in prepared],
            _new_executor(args), _new_analyzer(args), output=args.output,
            protected_files=[args.results], extra_outputs=[args.junit_output], jobs=args.jobs, regrade=regrade)
    results = BenchmarkReporter.from_json_dict(report)
    _write_junit(args, results, report["model_name"], report["metadata"])
    print(BenchmarkReporter.generate_cli_table(results, report["model_name"], report["metadata"]))
    return 0 if all(result.test_result.passed and not result.error_log for result in results) else 1


def cmd_report(args: argparse.Namespace) -> int:
    source_root = getattr(args, 'source_root', None)
    mapping_file = getattr(args, 'source_mapping', None)
    if args.format != 'sarif':
        for option, value in (('--source-root', source_root), ('--source-mapping', mapping_file)):
            if value is not None:
                print(f'Error: {option} is only valid with --format sarif', file=sys.stderr)
                return 1
    report_file = Path(args.results)
    if not report_file.is_file():
        print(f"Error: File not found: {args.results}", file=sys.stderr)
        return 1

    try:
        data = json.loads(report_file.read_text(encoding="utf-8"))
        results = BenchmarkReporter.from_json_dict(data)
        model_name = data.get("model_name", "unknown")
        render_metadata = copy.deepcopy(data.get("metadata") or {})
        if "sampling" in data:
            render_metadata.update(sampling=data["sampling"], collection_generation_summary=data.get("generation_summary"))
        output = getattr(args, "output", None)
        protected_roots = _benchmark_roots() + sample_checkpoint_roots([report_file], output)
        validate_output_paths([output], protected_files=[report_file], protected_roots=protected_roots)
        from aibenchmark_esw.metrics.exports import generate_sarif, render_report_csv
        from aibenchmark_esw.metrics.github_summary import github_summary
        from aibenchmark_esw.metrics.junit import (
            collection_results,
            render_collection_junit,
        )
        export_results = results
        if "samples" in data:
            export_results = [result for result in collection_results(data)
                              if not (result.provenance or {}).get('sample_pending')]
        source_mapping = None
        if args.format == 'sarif':
            from aibenchmark_esw.metrics.sarif_sources import resolve_sarif_sources
            if mapping_file:
                source_mapping = json.loads(mapping_file.read_text(encoding='utf-8'))
            _, source_paths = resolve_sarif_sources(
                export_results, source_root=source_root, source_mapping=source_mapping)
            validate_output_paths([getattr(args, 'output', None)],
                                  protected_files=[report_file, *([mapping_file] if mapping_file else []),
                                                   *(path for path in source_paths if path is not None)],
                                  protected_roots=protected_roots)
        rendered = (github_summary(data) if args.format == 'github-summary' else
                    render_report_csv(export_results, model_name, render_metadata) if args.format == "csv" else
                    generate_sarif(export_results, model_name, render_metadata,
                                   source_root=source_root,
                                   source_mapping=source_mapping) if args.format == "sarif" else
                    BenchmarkReporter.generate_html(results, model_name, render_metadata) if args.format == "html" else
                    (render_collection_junit(data) if 'samples' in data else
                     render_junit(results, model_name, render_metadata)) if args.format == "junit" else
                    BenchmarkReporter.generate_markdown(results, model_name, render_metadata) if args.format == "markdown"
                    else BenchmarkReporter.generate_cli_table(results, model_name, render_metadata))
        if getattr(args, "output", None):
            atomic_write_text(args.output, rendered)
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Error: Invalid results file: {error}", file=sys.stderr)
        return 1
    _print_export(args, rendered)
    return 0


def cmd_validate_report(args):
    from aibenchmark_esw.report_schema import report_schema, validate_report_structure
    if args.schema:
        print(json.dumps(report_schema(), indent=2))
        return 0
    if args.results is None:
        raise ValueError("Specify a report path or --schema")
    report = json.loads(args.results.read_text(encoding="utf-8"))
    validate_report_structure(report)
    BenchmarkReporter.from_json_dict(report, strict_summaries=True)
    print("Report structure and consistency: PASS")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        validate_output_paths([args.output], protected_files=args.results,
                              protected_roots=_benchmark_roots(args) + sample_checkpoint_roots(args.results, args.output))
        reports = [json.loads(Path(path).read_text(encoding="utf-8")) for path in args.results]
        comparison = compare_runs(reports)
        from aibenchmark_esw.metrics.comparison import comparison_regressions
        regressions = comparison_regressions(comparison, getattr(args, 'baseline_model', None),
            getattr(args, 'regression_threshold', 0.0)) if getattr(args, 'fail_on_regression', False) else []
        rendered = render_comparison(comparison, args.format, baseline_model=getattr(args, "baseline_model", None),
                                     regression_threshold=getattr(args, "regression_threshold", 0.0))
        if args.output:
            atomic_write_text(args.output, rendered)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(f"Error: Cannot compare reports: {error}", file=sys.stderr)
        return 1
    # CSV exports keep a regular schema; provenance warnings still go to stderr.
    if args.format in ("csv", "csv-long"):
        for warning in comparison["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
    _print_export(args, rendered, end="" if rendered.endswith("\n") else "\n")
    return 3 if regressions else 0


def cmd_aggregate(args):
    validate_output_paths([args.output], protected_files=args.results,
                          protected_roots=_benchmark_roots(args) + sample_checkpoint_roots(args.results, args.output))
    reports = [json.loads(Path(path).read_text(encoding="utf-8")) for path in args.results]
    summary = aggregate_runs(reports)
    rendered = render_aggregation(summary, args.format)
    if args.output:
        atomic_write_text(args.output, rendered)
    _print_export(args, rendered, end="" if rendered.endswith("\n") else "\n")
    return 0


def cmd_doctor(args):
    from aibenchmark_esw.doctor import run_doctor
    loader = DatasetLoader(getattr(args, "tasks_root", None), strict=False)
    _show_load_errors(loader)
    tasks = _select_tasks(loader, args)
    if not tasks:
        return 1
    output = getattr(args, "output", None)
    if output is not None:
        validate_output_paths([output], protected_roots=_input_roots(loader))
    report = run_doctor([_target_task(task, args) for task in tasks], loader, _new_executor(args),
                        args.check_references, analyzer=_new_analyzer(args))
    for check in report["checks"]:
        print(f"[{'PASS' if check['passed'] else 'FAIL'}] {check['name']}: {check['detail']}")
    if output is not None:
        if loader.load_errors:
            report.update(passed=False, dataset_load_errors=loader.load_errors)
        atomic_write_json(output, report)
        print(f"Readiness report saved to: {output}")
    return 0 if report["passed"] and not loader.load_errors else 1


def cmd_mutations(args):
    from aibenchmark_esw.mutations import run_mutations
    loader = DatasetLoader(getattr(args, "tasks_root", None))
    tasks = _select_tasks(loader, args)
    if not tasks:
        return 1
    validate_output_paths([args.output], protected_roots=_input_roots(loader))
    report = run_mutations([_target_task(task, args) for task in tasks], loader, _new_executor(args),
        auto=getattr(args, "auto", False), max_mutants=getattr(args, "max_mutants", 20),
        jobs=getattr(args, "jobs", 1), min_score=getattr(args, "min_score", 1.0))
    if args.output:
        atomic_write_json(args.output, report)
    for task in report["tasks"]:
        summary = f"{task['task_id']}: killed={task['killed']} survived={task['survived']} invalid={task['invalid']}"
        if "automatic" in task:
            automatic = task["automatic"]
            score = automatic["score"] if automatic["score"] is not None else "n/a"
            summary += (f" | automatic: killed={automatic['killed']} survived={automatic['survived']} "
                        f"invalid={automatic['invalid']} score={score}")
        print(summary)
    return 0 if report["passed"] else 1


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(2)

    dispatch = {
        "list": cmd_list,
        "validate": cmd_validate,
        "eval": cmd_eval,
        "run": cmd_run,
        "report": cmd_report,
        "validate-report": cmd_validate_report,
        "compare": cmd_compare,
        "aggregate": cmd_aggregate,
        "doctor": cmd_doctor,
        "mutations": cmd_mutations,
        "trend": cmd_trend,
        "replay": cmd_replay,
    }

    try:
        exit_code = dispatch[args.command](args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        exit_code = 1
    except KeyboardInterrupt:
        print("Interrupted. Any completed JSON checkpoint remains available.", file=sys.stderr)
        exit_code = 130
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
