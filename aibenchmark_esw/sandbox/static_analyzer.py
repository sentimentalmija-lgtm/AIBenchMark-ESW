import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from aibenchmark_esw.models import StaticSafetyMetrics
from aibenchmark_esw.sandbox.c_source import code_tokens, mask_noncode, original_line
from aibenchmark_esw.sandbox.process_runner import compiler_environment, run_bounded


def _balanced_end(text, start, opening="{", closing="}"):
    depth = 0
    for position in range(start, len(text)):
        depth += (text[position] == opening) - (text[position] == closing)
        if depth == 0:
            return position + 1
    return len(text)


def _reference_sites(masked):
    # Preserve offsets while masking all levels of aggregate member declarations.
    storage = list(masked)
    for aggregate in re.finditer(r"\b(?:struct|union)\s*\w*\s*\{", masked):
        end = _balanced_end(masked, aggregate.end() - 1)
        storage[aggregate.start():end] = [" " if c not in "\r\n" else c
                                          for c in masked[aggregate.start():end]]
    text = "".join(storage)
    braces, scopes = [], []
    for position, char in enumerate(text):
        if char == "{":
            braces.append(position)
        elif char == "}" and braces:
            scopes.append((braces.pop(), position + 1))
    functions = [match for match in re.finditer(r"\b(\w+)\s*\([^;{}]*\)\s*\{", text)
                 if match.group(1) not in {"if", "while", "for", "switch"}]

    def scope_at(position):
        parameter_scope = [(match.start(), _balanced_end(text, match.end() - 1)) for match in functions
                           if match.start() <= position < match.end()]
        enclosing = parameter_scope or [(start, end) for start, end in scopes if start < position < end]
        return min(enclosing, key=lambda pair: pair[1] - pair[0]) if enclosing else (0, len(text))

    shadows = []
    control_words = {"return", "case", "goto", "else", "sizeof", "break", "continue"}
    for declaration in re.finditer(r"\b([A-Za-z_]\w*)\s+(?:\*\s*)*([A-Za-z_]\w*)\s*(?=[=;,)\[])", text):
        if declaration.group(1) not in control_words:
            shadows.append((declaration.group(2), declaration.start(2), *scope_at(declaration.start(2))))
    for pointer in re.finditer(r"\b\w+\s*\(\s*\*\s*(\w+)\s*\)", text):
        shadows.append((pointer.group(1), pointer.start(1), *scope_at(pointer.start(1))))
    for definition in functions:
        prefix = text[max(text.rfind(";", 0, definition.start()), text.rfind("}", 0, definition.start())) + 1:definition.start()]
        if re.search(r"\bstatic\b", prefix):
            shadows.append((definition.group(1), 0, 0, len(text)))
    tokens = list(re.finditer(r"[A-Za-z_]\w*|->|[^\s]", text))
    sites: dict = {}
    for index, token in enumerate(tokens):
        name, position = token.group(), token.start()
        if index and tokens[index - 1].group() in (".", "->"):
            continue
        if any(name == declared and start <= position < end and position >= declaration
               for declared, declaration, start, end in shadows):
            continue
        sites.setdefault(name, position)
    return sites


class StaticAnalyzer:
    def configuration(self):
        rules = ["allocation-reference", "misra.15.1", "floating-types", "misra.4.6",
                 "host-process", "host-network", "host-filesystem"]
        if self.extended_rules:
            rules += ["stdio", "nonlocal-control", "nondeterminism", "misra.17.2", "misra.18.8", "alloca",
                      "heavy-library", "busy-wait"]
        return {"version": 4, "builtin_rules": rules, "extended_rules": self.extended_rules,
                "max_output_bytes": self.max_output_bytes, "max_findings": 200,
                "timeout_seconds": self.timeout_seconds,
                "basic_type_exceptions": ["plain int (status/main APIs)", "plain char (character data)"],
                "cppcheck_enabled": ["warning", "style", "performance", "portability"],
                "inconclusive": True, "standard": "task effective standard",
                "error_severities": ["error"], "warning_severities": ["warning", "style", "performance", "portability"]}

    def __init__(self, cppcheck_cmd: Optional[str] = None, timeout_seconds=30, extended_rules=False,
                 max_output_bytes=1048576):
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be finite and positive")
        self.timeout_seconds, self.extended_rules = timeout_seconds, extended_rules
        if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be a positive integer")
        self.max_output_bytes = max_output_bytes
        configured = cppcheck_cmd if cppcheck_cmd is not None else os.environ.get("AIBENCHMARK_ESW_CPPCHECK")
        self.cppcheck_cmd = None if configured == "off" else configured or shutil.which("cppcheck")

    def analyze(self, source_path: Path, include_dirs: Optional[list[Path]] = None,
                standard: str = "c99", executor=None) -> StaticSafetyMetrics:
        """
        Always check embedded rules; add cppcheck diagnostics when available.
        """
        metrics = self._heuristic_check(source_path)
        metrics.cppcheck_status = "disabled" if not self.cppcheck_cmd else "not_run"
        if self.cppcheck_cmd and source_path.exists():
            cppcheck_metrics = self._run_cppcheck(source_path, include_dirs, standard, executor)
            metrics.cppcheck_status = cppcheck_metrics.cppcheck_status
            metrics.cppcheck_diagnostic = cppcheck_metrics.cppcheck_diagnostic
            if cppcheck_metrics.cppcheck_status == "completed":
                metrics.error_count += cppcheck_metrics.error_count
                metrics.warning_count += cppcheck_metrics.warning_count
                metrics.violations.extend(cppcheck_metrics.violations)
                metrics.findings.extend(cppcheck_metrics.findings)
        return metrics

    def _run_cppcheck(self, source_path: Path, include_dirs: Optional[list[Path]] = None,
                      standard: str = "c99", executor=None) -> StaticSafetyMetrics:
        try:
            assert self.cppcheck_cmd is not None
            cmd = [
                self.cppcheck_cmd,
                "--enable=warning,style,performance,portability",
                "--inconclusive",
                f"--std={standard}",
                "--template={severity}:{id}:{file}:{line}:{message}",
                "--quiet",
            ]
            for directory in include_dirs or []:
                cmd += ["-I", str(directory)]
            cmd.append(str(source_path.resolve()))
            runner = executor._run_contained if executor and executor.containment else run_bounded
            proc = runner(cmd, env=None if executor and executor.containment else compiler_environment(),
                          timeout=self.timeout_seconds, max_output_bytes=self.max_output_bytes,
                          cwd=str(source_path.parent), isolation="process",
                          memory_limit_bytes=536870912,
                          cancel_event=getattr(executor, "cancel_event", None))
            output = (proc.stdout + (proc.stderr or b"")).decode("utf-8", errors="backslashreplace")
            if proc.returncode != 0:
                return StaticSafetyMetrics(cppcheck_status="failed",
                    cppcheck_diagnostic=f"cppcheck exited with {proc.returncode}: {output.strip()}")
            errors = 0
            warnings = 0
            violations = []
            findings: list = []

            for line in output.splitlines():
                if line.startswith("error:"):
                    errors += 1
                    violations.append(line.strip())
                elif line.startswith(("warning:", "style:", "performance:", "portability:")):
                    warnings += 1
                    violations.append(line.strip())
                else:
                    continue
                if len(findings) >= 200:
                    return StaticSafetyMetrics(cppcheck_status="failed",
                        cppcheck_diagnostic="cppcheck finding limit exceeded (200); analysis is incomplete")
                parts = line.split(":", 2)
                location = re.match(r"(.*):(\d+):(.*)", parts[2]) if len(parts) == 3 else None
                reported_file = location.group(1) if location else ""
                reported_path = Path(reported_file)
                resolved = (source_path.parent / reported_path).resolve()
                origin = ("candidate" if resolved == source_path.resolve() else "other") if reported_file else "unknown"
                if executor and executor.containment and reported_file == '/workspace/' + source_path.name:
                    origin = "candidate"
                if reported_file and not reported_path.is_absolute() and reported_path.parent == Path('.'):
                    origin = "unknown"
                findings.append({"rule_id": parts[1], "engine": "cppcheck", "severity": parts[0],
                    "message": location.group(3) if location else parts[2],
                    "file": reported_file or str(source_path), "source_origin": origin,
                    "line": int(location.group(2)) if location else None})

            return StaticSafetyMetrics(
                error_count=errors,
                warning_count=warnings,
                violations=violations,
                findings=findings,
                cppcheck_status="completed",
            )
        except (OSError, subprocess.SubprocessError, UnicodeError, ValueError) as error:
            return StaticSafetyMetrics(cppcheck_status="timeout" if isinstance(error, subprocess.TimeoutExpired) else "failed",
                                       cppcheck_diagnostic=str(error))

    def _heuristic_check(self, source_path: Path) -> StaticSafetyMetrics:
        if not source_path.exists():
            return StaticSafetyMetrics()

        with open(source_path, encoding="utf-8", errors="ignore") as f:
            code = f.read()

        errors = 0
        warnings = 0
        violations = []

        tokens = code_tokens(code)

        # Reject named allocation API references as well as direct calls.
        # Object macros and function-pointer bindings need no '(' after the
        # allocator name; scanning identifier tokens also catches those aliases.
        identifiers = set(tokens)
        masked = mask_noncode(code)
        # Struct declarations and member accesses name storage, not allocators.
        reference_sites = _reference_sites(masked)
        references = set(reference_sites)
        if references.intersection({"malloc", "calloc", "realloc", "free"}):
            errors += 1
            violations.append("MISRA-C Violation: Dynamic memory allocation API reference (malloc/calloc/realloc/free) detected.")

        # 2. Uncontrolled Goto (MISRA Rule 15.1)
        if "goto" in identifiers:
            warnings += 1
            violations.append("MISRA-C Advisory: Use of 'goto' statement.")

        # 3. Floating point in core routines (if integer-only target)
        if identifiers.intersection({"double", "float"}):
            warnings += 1
            violations.append("Notice: Floating-point types used in resource-constrained task.")

        # 4. Standard variable types instead of fixed-width (MISRA Rule 4.6)
        if identifiers.intersection({"long", "short", "unsigned", "signed"}):
            warnings += 1
            violations.append("MISRA-C Rule 4.6: Basic numerical types should use fixed-width typedefs.")

        # Host-capability rules are conservative named-reference checks, just
        # like allocation aliases. Object member access is not a host API call.
        # Local declarations include typedef-based parameters/callbacks. A
        # lexical check is deliberately conservative, not a complete C parser.
        categories = {
            "process execution": {"system", "popen", "_popen", "fork", "vfork", "posix_spawn",
                                  "posix_spawnp", "execl", "execlp", "execle", "execv", "execvp",
                                  "execvpe", "execve", "CreateProcessA", "CreateProcessW", "ShellExecuteA",
                                  "ShellExecuteW", "WinExec"},
            "network access": {"socket", "socketpair", "connect", "bind", "listen", "accept",
                               "send", "sendto", "recv", "recvfrom", "getaddrinfo", "WSASocketA",
                               "WSASocketW"},
            "filesystem access": {"fopen", "freopen", "fread", "fwrite", "open", "creat", "read",
                                  "write", "unlink", "remove", "rename", "CreateFileA", "CreateFileW",
                                  "opendir", "readdir", "closedir"},
        }
        headers = set(re.findall(r"(?m)^\s*#\s*include\s*[<\"]([^>\"]+)[>\"]",
                                 mask_noncode(code, keep_includes=True)))
        category_headers = {"process execution": {"sys/wait.h", "spawn.h"},
                            "network access": {"sys/socket.h", "winsock2.h", "netdb.h"},
                            "filesystem access": {"unistd.h", "fcntl.h", "dirent.h"}}
        for category, names in categories.items():
            found = sorted(references.intersection(names))
            if found or headers.intersection(category_headers[category]):
                errors += 1
                violations.append(f"Embedded safety: Host {category} API reference ({', '.join(found)}) detected.")

        findings = []
        for message in violations:
            if "allocation" in message:
                rule, severity, names = "builtin.allocation-reference", "error", {"malloc", "calloc", "realloc", "free"}
            elif "goto" in message:
                rule, severity, names = "builtin.misra.15.1", "warning", {"goto"}
            elif "Floating" in message:
                rule, severity, names = "builtin.floating-types", "warning", {"float", "double"}
            elif "4.6" in message:
                rule, severity, names = "builtin.misra.4.6", "warning", {"unsigned", "signed", "short", "long"}
            else:
                category = next(name for name in categories if name in message)
                rule, severity, names = "builtin.host-" + category.split()[0], "error", categories[category]
            if severity == "error":
                position = min((reference_sites[name] for name in names if name in reference_sites), default=None)
            else:
                match = re.search(r"\b(?:" + "|".join(re.escape(name) for name in sorted(names)) + r")\b", masked)
                position = match.start() if match else None
            findings.append({"rule_id": rule, "engine": "builtin", "severity": severity, "message": message,
                             "file": str(source_path), "source_origin": "candidate", "line": original_line(code, position) if position is not None else None})
        if self.extended_rules:
            for rule, position, message in self._extended_findings(masked, headers, reference_sites):
                warnings += 1
                violations.append(message)
                findings.append({"rule_id": "builtin." + rule, "engine": "builtin", "severity": "warning",
                                 "message": message, "file": str(source_path), "source_origin": "candidate",
                                 "line": original_line(code, position) if position is not None else None})
        return StaticSafetyMetrics(
            error_count=errors,
            warning_count=warnings,
            violations=violations,
            findings=findings,
        )

    def _extended_findings(self, masked, headers, reference_sites):
        groups = {"stdio": {"printf", "fprintf", "sprintf", "snprintf", "vprintf", "vfprintf", "vsprintf", "vsnprintf",
                            "puts", "fputs", "putchar", "fputc", "putc", "scanf", "fscanf", "sscanf", "vscanf", "vfscanf",
                            "vsscanf", "getchar", "getc", "fgets", "gets", "perror"},
                  "nonlocal-control": {"exit", "_Exit", "abort", "atexit", "quick_exit", "at_quick_exit",
                                       "setjmp", "longjmp", "signal", "raise"},
                  "nondeterminism": {"rand", "srand", "time", "clock"},
                  "alloca": {"alloca", "_alloca"}}
        for rule, names in groups.items():
            found = set(reference_sites) & names
            if found:
                yield rule, min(reference_sites[name] for name in found), "Embedded safety: " + rule + " API reference (" + ", ".join(sorted(found)) + ")"
        if headers & {"math.h", "complex.h"}:
            yield "heavy-library", None, "Embedded safety: math/complex library dependency"
        # Capture definitions and their balanced bodies, then detect call-graph
        # cycles, including mutual recursion. Members are excluded from edges.
        graph, locations = {}, {}
        for definition in re.finditer(r"\b(\w+)\s*\([^;{}]*\)\s*\{", masked):
            name = definition.group(1)
            if name in {"if", "while", "for", "switch"}:
                continue
            level, end = 1, definition.end()
            while end < len(masked) and level:
                level += (masked[end] == "{") - (masked[end] == "}")
                end += 1
            body = masked[definition.end():end]
            graph[name] = set(re.findall(r"(?<![.\w])(?<!->)\b(\w+)\s*\(", body))
            locations[name] = definition.start()
        def cyclic(start):
            pending, seen = list(graph.get(start, ())), set()
            while pending:
                child = pending.pop()
                if child == start:
                    return True
                if child not in seen:
                    seen.add(child)
                    pending.extend(graph.get(child, ()))
            return False
        recursive = sorted(name for name in graph if cyclic(name))
        if recursive:
            yield "misra.17.2", locations[recursive[0]], "MISRA-C Rule 17.2: Recursive call cycle (" + ", ".join(recursive) + ")"
        def variable_bound(expression):
            for size in reversed(list(re.finditer(r"\bsizeof\s*\(", expression))):
                end = _balanced_end(expression, size.end() - 1, "(", ")")
                expression = expression[:size.start()] + "0" + expression[end:]
            return any(not name.isupper() for name in re.findall(r"\b[A-Za-z_]\w*\b", expression))
        vla = next((match for match in re.finditer(r"\b([A-Za-z_]\w*)\s+\w+\s*\[([^\]]+)\]", masked)
                    if match.group(1) not in {"return", "else", "case", "goto", "sizeof"}
                    and variable_bound(match.group(2))), None)
        if vla:
            yield "misra.18.8", vla.start(), "MISRA-C Rule 18.8: Possible variable-length array"
        for busy in re.finditer(r"\bwhile\s*\(\s*(?:1|true)\s*\)|\bfor\s*\(\s*;\s*;\s*\)", masked):
            # A lexical advisory; loops with an explicit escape are accepted.
            start = busy.end()
            while start < len(masked) and masked[start].isspace():
                start += 1
            end = (_balanced_end(masked, start) if start < len(masked) and masked[start] == "{"
                   else masked.find(";", start) + 1)
            body = masked[start:end]
            if not re.search(r"\b(?:break|return|goto)\b", body):
                yield "busy-wait", busy.start(), "Embedded safety: Unbounded busy-wait loop"
