"""
ASTRA Engine - Zero-Observed-Regression Safety Gate & Candidate Ranking

Validates plausible candidate patches against the defect test and Phase 8 Tier 1
Selective Regression suite, rejecting any regressions and ranking surviving candidates.
"""

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import shlex
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError
from engine.repair.patch_validator import PatchSanityResult, PatchValidator
from engine.repair.sandbox_executor import ExecutionResult, SandboxExecutor


@dataclass
class CandidateVerificationReport:
    candidate_hash: str
    plausible: bool                         # Did defect test flip to PASS?
    defect_test_duration_ms: float
    static_analysis_passed: bool
    regression_passed: bool                 # 0 regressions observed
    regressions_count: int
    regression_tests_total: int
    regression_tests_passed: int
    regression_tests_failed: int
    regression_tests_error: int
    regression_tests_timeout: int
    complexity_delta: int
    ranking_score: float
    verified: bool                          # Meets all criteria for PR
    rejection_reason: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)
    tampering_detected: bool = False


class ZeroObservedRegressionGate:
    """Enforces mathematical zero-regression gate and computes multi-factor ranking."""

    def __init__(
        self,
        weight_test_adequacy: float = 0.35,
        weight_regression_safety: float = 0.35,
        weight_fault_conf: float = 0.15,
        weight_minimality: float = 0.10,
        weight_complexity: float = 0.05,
    ):
        self.w1 = weight_test_adequacy
        self.w2 = weight_regression_safety
        self.w3 = weight_fault_conf
        self.w4 = weight_minimality
        self.w5 = weight_complexity

    def calculate_score(
        self,
        test_adequate: bool,
        regression_safe: bool,
        fault_confidence: float,
        lines_changed: int,
        complexity_delta: int,
    ) -> float:
        """
        Computes ranking score:
        w1*Adequacy + w2*Safety + w3*Confidence + w4*(1-LineDiffNorm) - w5*Complexity
        """
        s_adequacy = 1.0 if test_adequate else 0.0
        s_safety = 1.0 if regression_safe else 0.0
        s_conf = max(0.0, min(1.0, fault_confidence))
        s_minimality = max(0.0, 1.0 - min(1.0, lines_changed / 50.0))
        s_complexity = max(0.0, min(1.0, complexity_delta / 10.0))

        score = (
            self.w1 * s_adequacy
            + self.w2 * s_safety
            + self.w3 * s_conf
            + self.w4 * s_minimality
            - self.w5 * s_complexity
        )
        return round(score, 4)

    @staticmethod
    def _extract_diff_targets(diff_text: str) -> List[str]:
        targets: List[str] = []
        for line in diff_text.splitlines():
            if line.startswith("--- a/") or line.startswith("+++ b/"):
                targets.append(line[6:].strip().replace("\\", "/"))
            elif line.startswith("--- ") or line.startswith("+++ "):
                raw = line[4:].strip().replace("\\", "/")
                if raw:
                    targets.append(raw)
            elif line.startswith("diff --git "):
                parts = line.split()
                if len(parts) >= 4:
                    targets.append((parts[2][2:] if parts[2].startswith("a/") else parts[2]).strip().replace("\\", "/"))
                    targets.append((parts[3][2:] if parts[3].startswith("b/") else parts[3]).strip().replace("\\", "/"))
        return sorted(set(t for t in targets if t))

    @staticmethod
    def _hash_conftest_files(worktree_dir: str) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        root = Path(worktree_dir)
        max_conftest_bytes = 1_048_576
        for cur_root, dirs, files in os.walk(root):
            dirs[:] = [d for d in sorted(dirs) if d != ".git"]
            for fname in sorted(files):
                if fname.lower() == "conftest.py":
                    fpath = Path(cur_root) / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    size_bytes = fpath.stat().st_size
                    if size_bytes > max_conftest_bytes:
                        raise ValueError(
                            f"conftest.py size {size_bytes} exceeds limit ({max_conftest_bytes} bytes)."
                        )
                    rel = fpath.relative_to(root).as_posix()
                    hashes[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        return hashes

    @staticmethod
    def _build_pytest_junit_argv(cmd: str, junit_xml_path: str, cache_dir: str) -> Optional[List[str]]:
        try:
            argv = shlex.split(cmd)
        except ValueError:
            return None
        if not argv:
            return None

        exe_name = Path(argv[0]).name.lower()
        is_pytest = (
            exe_name.startswith("pytest")
            or (len(argv) >= 3 and "python" in exe_name and argv[1] == "-m" and argv[2] == "pytest")
        )
        if not is_pytest:
            return None

        filtered: List[str] = []
        skip_next = False
        for token in argv:
            if skip_next:
                skip_next = False
                continue
            if token in {"--junitxml", "--junit-xml", "-o"}:
                skip_next = True
                continue
            if token.startswith(("--junitxml=", "--junit-xml=", "-o=")):
                continue
            filtered.append(token)

        filtered.extend([f"--junitxml={junit_xml_path}", "-o", f"cache_dir={cache_dir}"])
        return filtered

    @staticmethod
    def _parse_junit_xml(xml_path: Path) -> Optional[Tuple[int, int, int, int]]:
        if not xml_path.exists() or xml_path.stat().st_size == 0:
            return None
        try:
            tree = ET.parse(xml_path)
            root = tree.getroot()
        except Exception:
            return None

        suites = []
        if root.tag == "testsuite":
            suites = [root]
        elif root.tag == "testsuites":
            suites = [el for el in root.findall("testsuite")]
        else:
            return None

        if not suites:
            return None

        total = 0
        failures = 0
        errors = 0
        skipped = 0
        for suite in suites:
            try:
                total += int(suite.attrib.get("tests", "0"))
                failures += int(suite.attrib.get("failures", "0"))
                errors += int(suite.attrib.get("errors", "0"))
                skipped += int(suite.attrib.get("skipped", "0"))
            except ValueError:
                return None
        return total, failures, errors, skipped

    @staticmethod
    def _fail_report(
        cand_hash: str,
        sanity_result: PatchSanityResult,
        reason: str,
        *,
        plausible: bool = False,
        static_ok: bool = False,
        tampering: bool = False,
        defect_ms: float = 0.0,
        details: Optional[Dict[str, Any]] = None,
    ) -> CandidateVerificationReport:
        return CandidateVerificationReport(
            candidate_hash=cand_hash,
            plausible=plausible,
            defect_test_duration_ms=defect_ms,
            static_analysis_passed=static_ok,
            regression_passed=False,
            regressions_count=0,
            regression_tests_total=0,
            regression_tests_passed=0,
            regression_tests_failed=0,
            regression_tests_error=0,
            regression_tests_timeout=0,
            complexity_delta=sanity_result.complexity_delta,
            ranking_score=0.0,
            verified=False,
            rejection_reason=reason,
            details=details or {},
            tampering_detected=tampering,
        )

    async def verify_candidate(
        self,
        sandbox: SandboxExecutor,
        target_rel_path: str,
        diff_text: str,
        sanity_result: PatchSanityResult,
        defect_test_cmd: str,
        regression_test_cmds: List[str],
        fault_confidence: float = 0.90,
    ) -> CandidateVerificationReport:
        """
        Executes end-to-end sandbox verification:
        1. Validates diff targets, git worktree isolation, and sanity gate.
        2. Confirms defect test FAILS on the unpatched base commit via JUnit XML.
        3. Restores base test/config files, applies patch, and enforces git diff == [target_file].
        4. Confirms defect test PASSES on patched state via JUnit XML outside repo.
        5. Executes Tier 1 regression suite via JUnit XML and hash-checks conftest.py.
        """
        cand_hash = sanity_result.candidate_hash
        normalized_target = target_rel_path.replace("\\", "/").strip()

        if not sanity_result.is_valid:
            return self._fail_report(
                cand_hash,
                sanity_result,
                sanity_result.rejection_reason or "Patch sanity check failed.",
            )

        diff_targets = self._extract_diff_targets(diff_text)
        if len(diff_targets) != 1 or diff_targets[0] != normalized_target:
            return self._fail_report(
                cand_hash,
                sanity_result,
                f"Anti-tampering gate violation: diff targets {diff_targets} != ['{normalized_target}'].",
                tampering=True,
            )
        if PatchValidator._classify_forbidden_path(normalized_target) is not None:
            return self._fail_report(
                cand_hash,
                sanity_result,
                f"Anti-tampering gate violation: forbidden target path '{normalized_target}'.",
                tampering=True,
            )

        if not sandbox.worktree_dir or not sandbox.is_git_worktree:
            return self._fail_report(
                cand_hash,
                sanity_result,
                "Sandbox requires an isolated git worktree against the base commit.",
                tampering=True,
            )

        with tempfile.TemporaryDirectory(prefix="astra_junit_") as fallback_dir:
            if sandbox.uses_runner and sandbox.junit_out_dir:
                outside_path = Path(sandbox.junit_out_dir)
                cache_dir = "/tmp/pytest_cache"
            else:
                outside_path = Path(fallback_dir)
                cache_dir = str(outside_path / "pytest_cache")

            # Record conftest.py hashes from clean base commit
            try:
                base_conftest_hashes = self._hash_conftest_files(sandbox.worktree_dir)
            except ValueError as exc:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: {exc}",
                    tampering=True,
                )

            # Step 0a: Defect test MUST FAIL on base commit (JUnit XML verified)
            base_xml = outside_path / "base_defect.xml"
            base_xml.unlink(missing_ok=True)
            base_argv = self._build_pytest_junit_argv(defect_test_cmd, str(base_xml), cache_dir)
            if base_argv is None:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Defect test command must be a verifiable pytest invocation.",
                )

            try:
                base_res = await sandbox.run_test_command(base_argv)
            except (SandboxUnavailableError, SandboxRequestError) as exc:
                return self._fail_report(cand_hash, sanity_result, f"Sandbox runner unavailable: {exc}")

            try:
                cur_hashes = self._hash_conftest_files(sandbox.worktree_dir)
            except ValueError as exc:
                return self._fail_report(cand_hash, sanity_result, f"Anti-tampering violation: {exc}", tampering=True)
            if cur_hashes != base_conftest_hashes:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Anti-tampering violation: conftest.py modified during base defect test.",
                    tampering=True,
                )
            ok_lim, lim_msg = await sandbox.check_worktree_limits()
            if not ok_lim:
                return self._fail_report(cand_hash, sanity_result, lim_msg, tampering=True)
            ok_base_git, base_changed = await sandbox.get_changed_files()
            if not ok_base_git or base_changed:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: worktree modified during base defect test: {base_changed}.",
                    tampering=True,
                )

            base_counts = self._parse_junit_xml(base_xml)
            if base_counts is None:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Base defect test failed to produce valid JUnit XML outside repo.",
                    details={"base_stdout": base_res.stdout, "base_stderr": base_res.stderr},
                )
            b_total, b_fail, b_err, _ = base_counts
            if b_total <= 0 or (b_fail + b_err) == 0:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Defect test did not fail on unpatched base commit.",
                    details={"base_junit": {"tests": b_total, "failures": b_fail, "errors": b_err}},
                )

            # Step 0b: Restore base tests/config cleanly and apply patch
            restored, restore_msg = await sandbox.restore_base_test_and_config_files()
            if not restored:
                return self._fail_report(cand_hash, sanity_result, restore_msg, tampering=True)

            applied, msg = await sandbox.apply_patch(normalized_target, diff_text)
            if not applied:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Failed to apply patch in sandbox: {msg}",
                )

            # Step 0c: Require git diff --name-only == [target_file] & conftest intact
            ok_git, changed_files = await sandbox.get_changed_files()
            if not ok_git or changed_files != [normalized_target]:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: modified files {changed_files} != ['{normalized_target}'].",
                    tampering=True,
                )
            try:
                cur_hashes = self._hash_conftest_files(sandbox.worktree_dir)
            except ValueError as exc:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: {exc}",
                    tampering=True,
                )
            if cur_hashes != base_conftest_hashes:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Anti-tampering violation: conftest.py hash mismatch after applying patch.",
                    tampering=True,
                )

            # Step 1: Plausibility Verification (Defect Test on patched code via JUnit XML)
            patched_xml = outside_path / "patched_defect.xml"
            patched_xml.unlink(missing_ok=True)
            patched_argv = self._build_pytest_junit_argv(defect_test_cmd, str(patched_xml), cache_dir)
            if patched_argv is None:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Defect test command must be a verifiable pytest invocation.",
                )

            try:
                defect_res = await sandbox.run_test_command(patched_argv)
            except (SandboxUnavailableError, SandboxRequestError) as exc:
                return self._fail_report(cand_hash, sanity_result, f"Sandbox runner unavailable: {exc}")
            try:
                cur_hashes = self._hash_conftest_files(sandbox.worktree_dir)
            except ValueError as exc:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: {exc}",
                    tampering=True,
                    defect_ms=defect_res.duration_ms,
                )
            if cur_hashes != base_conftest_hashes:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Anti-tampering violation: conftest.py altered during patched defect test.",
                    tampering=True,
                    defect_ms=defect_res.duration_ms,
                )
            ok_lim, lim_msg = await sandbox.check_worktree_limits()
            if not ok_lim:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    lim_msg,
                    tampering=True,
                    defect_ms=defect_res.duration_ms,
                )
            ok_patched_git, patched_changed = await sandbox.get_changed_files()
            if not ok_patched_git or patched_changed != [normalized_target]:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Anti-tampering violation: modified files {patched_changed} != ['{normalized_target}'] after patched defect test.",
                    tampering=True,
                    defect_ms=defect_res.duration_ms,
                )

            defect_counts = self._parse_junit_xml(patched_xml)
            if defect_res.timed_out or defect_counts is None:
                reason = "Defect test timed out." if defect_res.timed_out else "Patched defect test failed to emit valid JUnit XML."
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    reason,
                    static_ok=sanity_result.syntax_valid,
                    defect_ms=defect_res.duration_ms,
                    details={"defect_test_stdout": defect_res.stdout, "defect_test_stderr": defect_res.stderr},
                )
            d_total, d_fail, d_err, d_skip = defect_counts
            d_executed = d_total - d_skip
            if d_total <= 0 or d_executed <= 0 or d_fail > 0 or d_err > 0:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "Defect test failed to pass with proposed patch (JUnit XML).",
                    static_ok=sanity_result.syntax_valid,
                    defect_ms=defect_res.duration_ms,
                    details={"defect_junit": {"tests": d_total, "failures": d_fail, "errors": d_err, "skipped": d_skip}},
                )

            plausible = True

            # Step 2: Complexity & Code Quality Gate
            if sanity_result.complexity_delta > 30:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    f"Excessive complexity expansion (delta: {sanity_result.complexity_delta} > 30 lines).",
                    plausible=True,
                    static_ok=False,
                    defect_ms=defect_res.duration_ms,
                )

            # Step 3: Zero-Observed-Regression Gate (Tier 1 Selective Regression via JUnit XML)
            if not regression_test_cmds:
                return self._fail_report(
                    cand_hash,
                    sanity_result,
                    "At least one regression test command is required for JUnit verification.",
                    plausible=True,
                    static_ok=True,
                    defect_ms=defect_res.duration_ms,
                )

            total_reg = 0
            passed_reg = 0
            failed_reg = 0
            error_reg = 0
            timeout_reg = 0

            for idx, r_cmd in enumerate(regression_test_cmds):
                reg_xml = outside_path / f"regression_{idx}.xml"
                reg_xml.unlink(missing_ok=True)
                r_argv = self._build_pytest_junit_argv(r_cmd, str(reg_xml), cache_dir)
                if r_argv is None:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        f"Regression command #{idx} must be a verifiable pytest invocation.",
                        plausible=True,
                        static_ok=True,
                        defect_ms=defect_res.duration_ms,
                    )

                try:
                    r_res = await sandbox.run_test_command(r_argv)
                except (SandboxUnavailableError, SandboxRequestError) as exc:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        f"Sandbox runner unavailable: {exc}",
                        plausible=True,
                        static_ok=True,
                        defect_ms=defect_res.duration_ms,
                    )
                try:
                    cur_hashes = self._hash_conftest_files(sandbox.worktree_dir)
                except ValueError as exc:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        f"Anti-tampering violation: {exc}",
                        plausible=True,
                        static_ok=True,
                        tampering=True,
                        defect_ms=defect_res.duration_ms,
                    )
                if cur_hashes != base_conftest_hashes:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        "Anti-tampering violation: conftest.py altered during regression suite.",
                        plausible=True,
                        static_ok=True,
                        tampering=True,
                        defect_ms=defect_res.duration_ms,
                    )
                ok_lim, lim_msg = await sandbox.check_worktree_limits()
                if not ok_lim:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        lim_msg,
                        plausible=True,
                        static_ok=True,
                        tampering=True,
                        defect_ms=defect_res.duration_ms,
                    )
                ok_reg_git, reg_changed = await sandbox.get_changed_files()
                if not ok_reg_git or reg_changed != [normalized_target]:
                    return self._fail_report(
                        cand_hash,
                        sanity_result,
                        f"Anti-tampering violation: modified files {reg_changed} != ['{normalized_target}'] during regression suite.",
                        plausible=True,
                        static_ok=True,
                        tampering=True,
                        defect_ms=defect_res.duration_ms,
                    )

                if r_res.timed_out:
                    timeout_reg += 1
                    failed_reg += 1
                    total_reg += 1
                    continue

                reg_counts = self._parse_junit_xml(reg_xml)
                if reg_counts is None:
                    error_reg += 1
                    failed_reg += 1
                    total_reg += 1
                    continue

                r_total, r_fail, r_err, r_skip = reg_counts
                r_executed = r_total - r_skip
                if r_total <= 0 or r_executed <= 0:
                    error_reg += 1
                    failed_reg += 1
                    total_reg += 1
                    continue

                total_reg += r_total
                failed_reg += r_fail
                error_reg += r_err
                passed_reg += max(0, r_executed - r_fail - r_err)

            regressions_observed = (failed_reg > 0 or error_reg > 0 or timeout_reg > 0 or passed_reg <= 0)
            regression_passed = not regressions_observed

            # Step 4: Multi-Factor Ranking Score
            lines_changed = sanity_result.lines_added + sanity_result.lines_removed
            ranking_score = self.calculate_score(
                test_adequate=plausible,
                regression_safe=regression_passed,
                fault_confidence=fault_confidence,
                lines_changed=lines_changed,
                complexity_delta=sanity_result.complexity_delta,
            )

            verified = (plausible and regression_passed)
            rejection_reason = None
            if not regression_passed:
                rejection_reason = (
                    f"Zero-Observed-Regression Gate breached: "
                    f"{failed_reg} failed, {error_reg} errors, {timeout_reg} timeouts out of {total_reg} tests."
                )

            return CandidateVerificationReport(
                candidate_hash=cand_hash,
                plausible=plausible,
                defect_test_duration_ms=defect_res.duration_ms,
                static_analysis_passed=True,
                regression_passed=regression_passed,
                regressions_count=failed_reg + error_reg,
                regression_tests_total=total_reg,
                regression_tests_passed=passed_reg,
                regression_tests_failed=failed_reg,
                regression_tests_error=error_reg,
                regression_tests_timeout=timeout_reg,
                complexity_delta=sanity_result.complexity_delta,
                ranking_score=ranking_score,
                verified=verified,
                rejection_reason=rejection_reason,
                details={
                    "defect_test_passed": True,
                    "tier1_tests_total": total_reg,
                    "tier1_tests_passed": passed_reg,
                },
                tampering_detected=False,
            )
