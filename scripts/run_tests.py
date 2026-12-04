"""Run explicitly classified offline unittest profiles (default: quick).

Examples (use the prepared project venv; nothing is installed automatically)::
    local-only\\venv\\Scripts\\python.exe -B scripts\\run_tests.py --list
    local-only\\venv\\Scripts\\python.exe -B scripts\\run_tests.py ui
    local-only\\venv\\Scripts\\python.exe -B scripts\\run_tests.py --full
    local-only\\venv\\Scripts\\python.exe -B scripts\\run_tests.py changed shiye/store.py --list

quick keeps complete backend/security/capacity coverage and critical daemon
cancellation regressions. ui includes the slow GUI/layout/long-text cases. full
also includes simulated-RTT benchmarks. --list parses AST only (no Qt import,
no test execution, no files created). Unknown test files fail classification;
unmapped changed paths conservatively select full. A quick pass is not a full
pass. Existing unittest skips are reported as incomplete with a nonzero exit.
Runtime temp/data stay in .agent-artifacts; logs/last.json in local-only/test-results.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time

# Also prevent bytecode when callers omit -B. Re-exec before any local imports;
# descendant subprocesses inherit the environment and use the same interpreter.
if __name__ == "__main__" and not sys.dont_write_bytecode:
    os.execv(sys.executable, [sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]])
sys.dont_write_bytecode = True
# -I removes the script directory too; import only our trusted helper explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manifest import ManifestError, select

ROOT = Path(__file__).resolve().parents[1]


def arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("profile", nargs="?", choices=("quick", "ui", "full", "changed"), default=None)
    parser.add_argument("paths", nargs="*", help="changed files; no Git commands or working-tree changes are performed")
    parser.add_argument("--full", action="store_true", help="alias for the full profile")
    parser.add_argument("--list", action="store_true", help="print exact test IDs and selection rules without importing tests")
    args = parser.parse_intermixed_args(argv)
    if args.full and args.profile not in (None, "full"):
        parser.error("--full cannot be combined with another profile")
    args.profile = "full" if args.full else (args.profile or "quick")
    if args.paths and args.profile != "changed":
        parser.error("paths are only accepted after changed")
    return args


class Tee:
    """Stream unittest output to its console and a UTF-8 local log."""
    def __init__(self, console, log):
        self.console = console
        self.log = log

    def write(self, value):
        self.console.write(value)
        self.log.write(value)
        self.flush()
        return len(value)

    def flush(self):
        self.console.flush()
        self.log.flush()

    def __getattr__(self, name):
        return getattr(self.console, name)


def execute(args, ids: list[str], reasons: list[str]) -> int:
    import contextlib
    import tempfile
    import unittest

    started_at = datetime.now(timezone.utc)
    stamp = started_at.strftime("%Y%m%dT%H%M%S.%fZ") + f"-{os.getpid()}"
    run_root = ROOT / ".agent-artifacts" / "test-runs" / stamp
    temporary = run_root / "temp"
    temporary.mkdir(parents=True)
    os.environ.update({
        "SHIYE_DATA_DIR": str(run_root / "data"),
        "TEMP": str(temporary), "TMP": str(temporary), "TMPDIR": str(temporary),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    # Override a value cached before the environment was set, without ever using
    # a caller's real SHIYE_DATA_DIR or operating-system user data for tests.
    tempfile.tempdir = str(temporary)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    output = ROOT / "local-only" / "test-results"
    output.mkdir(parents=True, exist_ok=True)
    log_path = output / f"{stamp}-{args.profile}.log"
    metrics = {
        "profile": args.profile, "changed_paths": args.paths,
        "selected": len(ids), "selected_ids": ids, "selection_rules": reasons,
        "started_at_utc": started_at.isoformat(), "python": sys.executable,
        "log_path": str(log_path), "temp_directory": str(run_root),
        "status": "error", "tests_run": 0, "skipped": 0,
        "failures": 0, "errors": 0, "unexpected_successes": 0,
        "expected_failures": 0, "test_durations_seconds": {},
    }
    start = time.perf_counter()

    class TimedResult(unittest.TextTestResult):
        def startTest(self, test):
            self._test_start = time.perf_counter()
            super().startTest(test)

        def stopTest(self, test):
            metrics["test_durations_seconds"][test.id()] = round(time.perf_counter() - self._test_start, 6)
            super().stopTest(test)

    code = 2
    try:
        with log_path.open("w", encoding="utf-8", buffering=1) as log:
            with contextlib.redirect_stdout(Tee(sys.stdout, log)), contextlib.redirect_stderr(Tee(sys.stderr, log)):
                print(f"Profile: {args.profile}; selected {len(ids)} tests (not a full-suite claim unless profile=full)", flush=True)
                for reason in reasons:
                    print("  " + reason, flush=True)
                loader = unittest.TestLoader()
                suite = loader.loadTestsFromNames(ids)
                if loader.errors:
                    raise RuntimeError("Test loading failed:\n" + "\n".join(loader.errors))
                if suite.countTestCases() != len(ids):
                    raise RuntimeError(f"AST/runtime count mismatch: selected {len(ids)}, loaded {suite.countTestCases()}")
                if args.profile == "quick" and "PySide6.QtWidgets" in sys.modules:
                    raise RuntimeError("quick unexpectedly imported QtWidgets; reclassify its dependency instead of skipping tests")
                result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=TimedResult).run(suite)
                metrics.update({
                    "tests_run": result.testsRun, "skipped": len(result.skipped),
                    "skipped_ids": [test.id() for test, _ in result.skipped],
                    "failures": len(result.failures), "errors": len(result.errors),
                    "unexpected_successes": len(result.unexpectedSuccesses),
                    "expected_failures": len(result.expectedFailures),
                })
                complete = result.testsRun == len(ids) and not result.skipped
                success = result.wasSuccessful() and complete
                metrics["status"] = "passed" if success else ("incomplete" if result.wasSuccessful() else "failed")
                code = 0 if success else 1
                if not complete:
                    print(f"INCOMPLETE: ran {result.testsRun}/{len(ids)}, skipped {len(result.skipped)}; not reported as a pass.")
    except KeyboardInterrupt:
        metrics["status"] = "interrupted"
        code = 130
    except Exception as exc:
        metrics["error_type"] = type(exc).__name__
        print(f"Test runner error: {exc}", file=sys.stderr)
    finally:
        metrics["duration_seconds"] = round(time.perf_counter() - start, 6)
        metrics["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(metrics, ensure_ascii=False, indent=2) + "\n"
        (output / f"{stamp}-{args.profile}.json").write_text(payload, encoding="utf-8")
        # Atomic replace keeps the previous complete metrics if a write fails.
        last_temp = output / f"last-{stamp}.tmp"
        last_temp.write_text(payload, encoding="utf-8")
        os.replace(last_temp, output / "last.json")
        print(f"{args.profile}: {metrics['status']}; {metrics['tests_run']}/{len(ids)} run, "
              f"{metrics['skipped']} skipped; {metrics['duration_seconds']:.3f}s. Log: {log_path}")
    return code


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        ids, reasons, found = select(ROOT, args.profile, args.paths)
    except (ManifestError, SyntaxError) as exc:
        print(f"Test manifest error: {exc}", file=sys.stderr)
        return 2
    if not ids:
        print("Test manifest selected zero tests; refusing an empty pass.", file=sys.stderr)
        return 2
    if args.list:
        all_count = sum(len(methods) for methods in found.values())
        print(f"Profile: {args.profile}; selected {len(ids)} of {all_count} tests; AST listing only (not executed).")
        for reason in reasons:
            print("Rule: " + reason)
        for identity in ids:
            print(identity)
        return 0
    return execute(args, ids, reasons)


if __name__ == "__main__":
    raise SystemExit(main())
