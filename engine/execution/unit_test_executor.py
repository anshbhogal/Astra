"""Unit Test Executor for ASTRA Gen-2 (G2-03).

Executes synthesized pytest suites in isolated workdir with coverage measurement
and structured JSON report parsing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from engine.analyzer.function_extractor import FunctionContract
from engine.generator.mock_synthesizer import MockSynthesizer
from engine.generator.unit_test_synthesizer import UnitTestSynthesizer
from engine.execution.sandbox_client import SandboxClient, SandboxUnavailableError


@dataclass
class TestCaseResult:
    test_case_id: str
    status: str
    execution_time_ms: float
    error_message: Optional[str] = None


@dataclass
class UnitTestExecutionResult:
    total_tests: int
    passed_tests: int
    failed_tests: int
    skipped_tests: int
    duration_ms: float
    pass_rate: float
    line_coverage_percent: Optional[float]
    test_outcomes: List[Dict[str, Any]]
    raw_stdout: str
    exit_code: int
    skipped_generation_count: int = 0
    skipped_generation_reasons: List[Dict[str, str]] = field(default_factory=list)
    generation_scope: str = "contract_smoke"

    @property
    def test_results(self) -> List[TestCaseResult]:
        results = []
        for o in self.test_outcomes:
            outcome_val = str(o.get("outcome", "")).upper()
            status_val = "PASSED" if outcome_val == "PASSED" else "FAILED"
            results.append(TestCaseResult(
                test_case_id=o.get("nodeid", ""),
                status=status_val,
                execution_time_ms=round(float(o.get("duration", 0)) * 1000, 2),
                error_message=o.get("crash_message")
            ))
        return results


class UnitTestExecutor:
    """Orchestrates test file generation, sandbox execution, and result ingestion."""

    @classmethod
    def prepare_repo_tests(
        cls,
        repo_root: str,
        contracts: List[FunctionContract],
        output_dir: Optional[str] = None,
        reuse_existing_test_file: bool = False,
    ) -> tuple[Path, int, List[Dict[str, str]]]:
        """Materialize conftest.py and (unless edited/reused) synthesized test_unit_astra.py before execution."""
        root_path = Path(repo_root).resolve()
        tests_dir = Path(output_dir or (root_path / "tests" / "generated" / "astra")).resolve()
        tests_dir.mkdir(parents=True, exist_ok=True)

        conftest_path = tests_dir / "conftest.py"
        conftest_path.write_text(MockSynthesizer.generate_conftest_content(), encoding="utf-8")

        test_file = tests_dir / "test_unit_astra.py"
        if reuse_existing_test_file and test_file.is_file():
            return test_file, 0, []

        synth_report = UnitTestSynthesizer.synthesize_suite_with_report(
            contracts=contracts,
            module_name=root_path.name,
            repo_root=(
                "/workspace"
                if (
                    Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch")).is_dir()
                    and root_path.is_relative_to(Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch")).resolve())
                )
                else str(root_path)
            ),
        )
        test_file.write_text(synth_report.code, encoding="utf-8")
        return test_file, synth_report.skipped_count, synth_report.skipped_reasons

    @classmethod
    def execute_for_repo(
        cls,
        repo_root: str,
        contracts: List[FunctionContract],
        output_dir: Optional[str] = None,
        reuse_existing_test_file: bool = False,
    ) -> UnitTestExecutionResult:
        test_file, synth_skipped_count, synth_skipped_reasons = cls.prepare_repo_tests(
            repo_root,
            contracts,
            output_dir=output_dir,
            reuse_existing_test_file=reuse_existing_test_file,
        )
        return cls.run_prepared_tests(
            repo_root,
            test_file,
            output_dir=output_dir,
            synth_skipped_count=synth_skipped_count,
            synth_skipped_reasons=synth_skipped_reasons,
        )

    @classmethod
    def run_prepared_tests(
        cls,
        repo_root: str,
        test_file: Path,
        *,
        output_dir: Optional[str] = None,
        synth_skipped_count: int = 0,
        synth_skipped_reasons: Optional[List[Dict[str, str]]] = None,
    ) -> UnitTestExecutionResult:
        synth_skipped_reasons = list(synth_skipped_reasons or [])
        root_path = Path(repo_root).resolve()
        tests_dir = Path(output_dir or (root_path / "tests" / "generated" / "astra")).resolve()

        report_json_path = tests_dir / ".report.json"
        if report_json_path.exists():
            report_json_path.unlink(missing_ok=True)

        rel_test_file = "tests/generated/astra/test_unit_astra.py"
        try:
            rel_test_file = test_file.relative_to(root_path).as_posix()
        except ValueError:
            pass

        scratch_base = Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch"))
        in_runner_scratch = scratch_base.is_dir() and root_path.is_relative_to(scratch_base.resolve())
        unit_job_id = f"unit_{uuid.uuid4().hex[:10]}"
        temp_fallback_dir: Optional[str] = None
        if scratch_base.is_dir():
            junit_out_dir = scratch_base / "apr" / unit_job_id
            junit_out_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(junit_out_dir, 0o777)
            except OSError:
                pass
        else:
            temp_fallback_dir = tempfile.mkdtemp(prefix="astra_unit_junit_")
            junit_out_dir = Path(temp_fallback_dir)

        junit_xml_host = junit_out_dir / "unit_report.xml"
        cov_json_host = junit_out_dir / "coverage.json"
        sandbox_client = SandboxClient()

        _cov_wrapper = (
            "import importlib.util, subprocess, sys; "
            "test_target, junit_out, cache_dir, cov_src, cov_json = sys.argv[1:6]; "
            "has_cov = importlib.util.find_spec('coverage') is not None; "
            "cmd = ([sys.executable, '-m', 'coverage', 'run', '--data-file=/tmp/.coverage', "
            f"'--source=' + cov_src, '--omit=*/tests/*,*/test_*', '-m', 'pytest', test_target, "
            "'--junitxml=' + junit_out, '-o', 'cache_dir=' + cache_dir, '-v', '--tb=long'] "
            "if has_cov else [sys.executable, '-m', 'pytest', test_target, '--junitxml=' + junit_out, "
            "'-o', 'cache_dir=' + cache_dir, '-v', '--tb=long']); "
            "r = subprocess.run(cmd); "
            "(subprocess.run([sys.executable, '-m', 'coverage', 'json', '--data-file=/tmp/.coverage', "
            "'-o', cov_json], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if has_cov else None); "
            "sys.exit(r.returncode)"
        )

        try:
            # 3. Execute Pytest inside isolated Sandbox Runner using stdlib JUnit XML + coverage JSON output
            if in_runner_scratch:
                cmd = [
                    "python", "-c", _cov_wrapper,
                    rel_test_file,
                    "/junit_out/unit_report.xml",
                    "/tmp/pytest_cache",
                    "/workspace",
                    "/junit_out/coverage.json",
                ]
                env = {
                    "PYTHONPATH": "/workspace",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                output_arg: Optional[str] = str(junit_out_dir)
            else:
                cmd = [
                    "python", "-c", _cov_wrapper,
                    str(test_file),
                    str(junit_xml_host),
                    str(junit_out_dir / "pytest_cache"),
                    str(root_path),
                    str(cov_json_host),
                ]
                env = {
                    "PYTHONPATH": f"{root_path}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                output_arg = None

            start_time = time.time()
            sandbox_res = sandbox_client.execute(
                command=cmd,
                workspace_path=str(root_path),
                timeout_seconds=45,
                environment=env,
                image=os.environ.get("UNIT_SANDBOX_IMAGE", "astra-sandbox_runner:latest"),
                output_path=output_arg,
            )

            raw_stdout = sandbox_res.stdout or sandbox_res.stderr or ""
            exit_code = sandbox_res.exit_code
            if sandbox_res.timed_out:
                raw_stdout += "\n\n[ASTRA TIMEOUT] Suite execution exceeded 45s sandbox limit. Process terminated gracefully."

            duration_ms = sandbox_res.duration_ms or round((time.time() - start_time) * 1000, 2)

            total = 0
            passed = 0
            failed = 0
            skipped = 0
            outcomes: List[Dict[str, Any]] = []
            line_coverage_percent: Optional[float] = None

            if junit_xml_host.exists() and junit_xml_host.stat().st_size > 0:
                try:
                    tree = ET.parse(junit_xml_host)
                    root_el = tree.getroot()
                    suites = [root_el] if root_el.tag == "testsuite" else list(root_el.findall("testsuite"))
                    for suite_el in suites:
                        for tc in suite_el.findall("testcase"):
                            tc_name = tc.attrib.get("name", "")
                            dur = float(tc.attrib.get("time", "0") or 0)
                            fail_el = tc.find("failure")
                            err_el = tc.find("error")
                            skip_el = tc.find("skipped")
                            nodeid = f"{rel_test_file}::{tc_name}" if tc_name else rel_test_file
                            if fail_el is not None or err_el is not None:
                                target_el = fail_el if fail_el is not None else err_el
                                msg = (target_el.attrib.get("message") or "").strip()
                                body = (target_el.text or "").strip()
                                crash_msg = f"{msg}\n{body}".strip() if body else msg
                                outcomes.append({
                                    "nodeid": nodeid,
                                    "outcome": "failed",
                                    "duration": dur,
                                    "crash_message": crash_msg or "Test failed",
                                })
                                failed += 1
                            elif skip_el is not None:
                                outcomes.append({"nodeid": nodeid, "outcome": "skipped", "duration": dur, "crash_message": None})
                                skipped += 1
                            else:
                                outcomes.append({"nodeid": nodeid, "outcome": "passed", "duration": dur, "crash_message": None})
                                passed += 1
                            total += 1
                except Exception:
                    pass
            elif report_json_path.exists():
                try:
                    rep_data = json.loads(report_json_path.read_text(encoding="utf-8"))
                    summary = rep_data.get("summary", {})
                    total = summary.get("total", 0)
                    passed = summary.get("passed", 0)
                    failed = summary.get("failed", 0)
                    skipped = summary.get("skipped", 0)

                    for t in rep_data.get("tests", []):
                        outcomes.append({
                            "nodeid": t.get("nodeid"),
                            "outcome": t.get("outcome"),
                            "duration": t.get("duration", 0),
                            "crash_message": t.get("call", {}).get("crash", {}).get("message")
                        })
                except Exception:
                    pass

            if cov_json_host.exists() and cov_json_host.stat().st_size > 0:
                try:
                    cov_data = json.loads(cov_json_host.read_text(encoding="utf-8"))
                    totals = cov_data.get("totals") or {}
                    num_stmts = int(totals.get("num_statements", 0) or 0)
                    if num_stmts > 0 and totals.get("percent_covered") is not None:
                        line_coverage_percent = round(float(totals["percent_covered"]), 1)
                except Exception:
                    line_coverage_percent = None

            if total == 0:
                total = passed + failed

            pass_rate = round((passed / total) * 100.0, 1) if total > 0 else 0.0
        finally:
            def _rm_onerror(_fn, p, _exc):
                try:
                    os.chmod(p, 0o700)
                    _fn(p)
                except Exception:
                    pass

            shutil.rmtree(junit_out_dir, onerror=_rm_onerror)
            if scratch_base.is_dir() and junit_out_dir.exists():
                try:
                    sandbox_client.cleanup_apr_scratch(unit_job_id)
                except Exception:
                    pass

        return UnitTestExecutionResult(
            total_tests=total,
            passed_tests=passed,
            failed_tests=failed,
            skipped_tests=skipped,
            duration_ms=duration_ms,
            pass_rate=pass_rate,
            line_coverage_percent=line_coverage_percent,
            test_outcomes=outcomes,
            raw_stdout=raw_stdout,
            exit_code=exit_code,
            skipped_generation_count=synth_skipped_count,
            skipped_generation_reasons=synth_skipped_reasons,
            generation_scope="contract_smoke",
        )
